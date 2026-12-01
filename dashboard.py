"""IronWolf Control Center: Discord-OAuth protected web dashboard.

The dashboard only edits allow-listed server settings and command toggles.
New module files are generated as downloadable templates and are never executed
automatically by the running bot.
"""
import base64
import hmac
import inspect
import re
import asyncio
import html
import json
import os
import secrets
import sqlite3
import threading
import sys
import time
from functools import lru_cache
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
import requests
from flask import Flask, abort, redirect, request, session, url_for, make_response, send_file
from storage import data_path
from premium import PREMIUM_FEATURES, PLAN_FEATURES, account_plan, guild_has_feature, guild_plan, guild_trial_active, grant_manual_premium, revoke_manual_premium, sync_manual_grants, PREMIUM_ADMIN_ID
from wolfmirror import simulate_scenario, SCENARIOS
from wolfchronicle import INCIDENT_TYPES, SEVERITIES, STATUSES, create_incident, list_incidents, update_incident
from wolfanalytics import get_stats as wolfanalytics_get_stats, get_timeline as wolfanalytics_get_timeline
DISCORD_API = "https://discord.com/api/v10"
MANAGE_GUILD = 0x20
ADMINISTRATOR = 0x8
MODULE_OUTPUT_DIR = data_path("created_modules")
MODULE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
SYSTEM_MODULES_FILE = data_path("system_modules.json")


def _system_modules_read():
    try:
        value = json.loads(SYSTEM_MODULES_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _system_modules_write(value):
    temporary = SYSTEM_MODULES_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, SYSTEM_MODULES_FILE)


WEBSITE_VERSION = "1.0.0"

app = Flask("ironwolf_dashboard")
app.secret_key = os.getenv("DASHBOARD_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
    SESSION_REFRESH_EACH_REQUEST=False,
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,
)

@app.route("/healthz", methods=["GET"])
def healthz():
    """Lightweight Railway/GitHub Actions health check; does not expose secrets."""
    try:
        probe = data_path(".health-check")
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError:
        return {"status": "unhealthy", "checks": {"storage": "failed"}}, 503
    return {"status": "ok", "checks": {"web": "ok", "storage": "ok"}}, 200

_bot = None
_config = None
_save_json = None
_guild_config = None
_oauth_state = None
_guild_cache = {}
_guild_cache_lock = threading.Lock()
_GUILD_CACHE_TTL = 45
_GUILD_CACHE_STALE_TTL = 300



TEXT_SETTINGS = {
    "welcome_message": {
        "label": "Welcome message",
        "help": "Placeholders: {mention}, {server}, {count}",
        "max_length": 1000,
    },
    "leave_message": {
        "label": "Goodbye message",
        "help": "Placeholders: {user}, {server}, {count}",
        "max_length": 1000,
    },

}
BOOL_SETTINGS = {
    "welcome_bots_enabled": "Send welcome messages to bot accounts",
    "welcome_dm_enabled": "Send a private welcome DM to new members",
    "invite_tracker_enabled": "Enable Invite Tracker",
    "automod_enabled": "AutoMod",
    "anti_nuke_enabled": "Enable Anti-Nuke protection",
    "anti_raid_enabled": "Enable Anti-Raid protection",
}
CHANNEL_SETTINGS = {
    "welcome_channel": "Public welcome channel",
    "goodbye_channel": "Goodbye channel",
    "birthday_channel": "Birthday channel",
    "invite_log_channel": "Invite Tracker log channel",
    "security_log_channel": "Security log channel",
    "analytics_log_channel": "WolfAnalytics report channel",
    "verify_channel": "Verification channel",
    "registration_channel": "Registration channel",
    "ticket_log_channel": "Ticket log channel",
    "activity_log_channel": "Activity log channel",
    "suggestion_channel": "Suggestion channel",
    "ticket_category": "Ticket category",
    "log_channel_id": "Moderation log channel",
}
ROLE_SETTINGS = {
    "support_role": "Support role",
    "verified_role": "Verified role",
    "unverified_role": "Unverified role",
    "trusted_security_role": "Trusted security role",
}

NUMBER_SETTINGS = {
    "anti_nuke_threshold": {"label": "Anti-Nuke threshold", "help": "Suspicious actions within 60 seconds (2–10).", "min": 2, "max": 10, "default": 4},
    "raid_threshold": {"label": "Anti-Raid threshold", "help": "Member joins within the detection window (3–30).", "min": 3, "max": 30, "default": 8},
}

VOICE_CHANNEL_SETTINGS = {
    "tempvoice_trigger": "Temporary voice trigger",
}

CATEGORY_SETTINGS = {
    "tempvoice_category": "Temporary voice channel category",
}



_STEAM_OPENID_ENDPOINT = "https://steamcommunity.com/openid/login"
_STEAM_OPENID_NS = "http://specs.openid.net/auth/2.0"
_STEAM_LINK_STORE = data_path("steam_account_links.json")
_STEAM_LINK_LOCK = threading.Lock()
_STEAM_LINK_TTL_SECONDS = 600


def _steam_callback_config():
    """Return the explicitly configured HTTPS Steam OpenID callback and origin."""
    callback_uri = (os.getenv("STEAM_OPENID_RETURN_URI") or "").strip()
    parsed = urlparse(callback_uri)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path != "/gaming/steam/callback"
    ):
        raise ValueError(
            "Steam-Verknüpfung ist noch nicht konfiguriert. Setze in Railway "
            "STEAM_OPENID_RETURN_URI auf die öffentliche HTTPS-Adresse "
            "mit dem Pfad /gaming/steam/callback."
        )
    origin = f"https://{parsed.netloc}"
    return callback_uri, origin


def _steam_read_store_locked():
    try:
        value = json.loads(_STEAM_LINK_STORE.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            value.setdefault("pending", {})
            value.setdefault("accounts", {})
            if isinstance(value["pending"], dict) and isinstance(value["accounts"], dict):
                return value
    except (OSError, json.JSONDecodeError):
        pass
    return {"pending": {}, "accounts": {}}


def _steam_write_store_locked(value):
    temp = _STEAM_LINK_STORE.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, _STEAM_LINK_STORE)


def _create_steam_link_url(guild_id, discord_user_id):
    if not guild_id:
        raise ValueError("Steam kann nur über einen Verifizierungsbutton inside a Discord server verknüpft werden.")
    callback_uri, origin = _steam_callback_config()
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _STEAM_LINK_LOCK:
        store = _steam_read_store_locked()
        store["pending"] = {
            key: row for key, row in store["pending"].items()
            if isinstance(row, dict) and float(row.get("expires_at", 0) or 0) > now - 86400
        }
        store["pending"][token] = {
            "discord_id": str(discord_user_id),
            "guild_id": str(guild_id),
            "created_at": now,
            "expires_at": now + _STEAM_LINK_TTL_SECONDS,
            "status": "pending",
        }
        _steam_write_store_locked(store)
    return origin + "/gaming/steam/start?" + urlencode({"token": token})


def _steam_get_pending(token):
    now = time.time()
    with _STEAM_LINK_LOCK:
        store = _steam_read_store_locked()
        row = store["pending"].get(token)
        if not isinstance(row, dict) or float(row.get("expires_at", 0) or 0) <= now:
            return None
        return dict(row)


def _steam_claim_pending(token):
    now = time.time()
    with _STEAM_LINK_LOCK:
        store = _steam_read_store_locked()
        row = store["pending"].get(token)
        if (
            not isinstance(row, dict)
            or row.get("status") != "pending"
            or float(row.get("expires_at", 0) or 0) <= now
        ):
            return None
        row["status"] = "processing"
        store["pending"][token] = row
        _steam_write_store_locked(store)
        return dict(row)


def _steam_set_pending_status(token, status):
    with _STEAM_LINK_LOCK:
        store = _steam_read_store_locked()
        row = store["pending"].get(token)
        if isinstance(row, dict):
            row["status"] = status
            store["pending"][token] = row
            _steam_write_store_locked(store)


def _steam_profile_name(steam_id):
    """Best-effort lookup of a public Steam profile name; SteamID remains the verified identity."""
    try:
        response = requests.get(
            "https://steamcommunity.com/profiles/" + steam_id,
            params={"xml": "1"},
            timeout=8,
            headers={"User-Agent": "IronWolf account verification"},
        )
        response.raise_for_status()
        match = re.search(r"<steamID><!\[CDATA\[(.*?)\]\]></steamID>", response.text, re.DOTALL)
        if match:
            name = html.unescape(match.group(1)).strip()
            if name:
                return name[:32]
    except requests.RequestException as exc:
        print(f"[STEAM LINK] Public profile name lookup failed: {type(exc).__name__}", flush=True)
    return ""


def _steam_save_verified_account(token, steam_id, username=""):
    """Persist a verified SteamID once; never allow it to be claimed by another Discord user."""
    with _STEAM_LINK_LOCK:
        store = _steam_read_store_locked()
        pending = store["pending"].get(token)
        if not isinstance(pending, dict) or pending.get("status") != "processing":
            return False, "Der Verknüpfungslink wurde bereits verwendet oder ist abgelaufen."
        discord_id = str(pending.get("discord_id", ""))
        guild_id = str(pending.get("guild_id", ""))
        for owner_id, account in store["accounts"].items():
            if isinstance(account, dict) and str(account.get("steam_id")) == steam_id and str(owner_id) != discord_id:
                pending["status"] = "rejected"
                store["pending"][token] = pending
                _steam_write_store_locked(store)
                return False, "Dieses Steam-Konto ist bereits mit einem anderen Discord-Konto verknüpft."
        existing = store["accounts"].get(discord_id)
        if isinstance(existing, dict) and str(existing.get("steam_id")) != steam_id:
            pending["status"] = "rejected"
            store["pending"][token] = pending
            _steam_write_store_locked(store)
            return False, "Dein Discord-Konto ist bereits mit einem anderen Steam-Konto verknüpft. Bitte wende dich an die Serveradministration."
        account = existing if isinstance(existing, dict) else {
            "discord_id": discord_id,
            "steam_id": steam_id,
            "linked_at": datetime.now(timezone.utc).isoformat(),
            "guild_ids": [],
        }
        account["steam_id"] = steam_id
        if username:
            account["username"] = str(username)[:100]
        guild_ids = account.get("guild_ids", [])
        if not isinstance(guild_ids, list):
            guild_ids = []
        if guild_id not in [str(value) for value in guild_ids]:
            guild_ids.append(guild_id)
        account["guild_ids"] = guild_ids
        account["last_verified_at"] = datetime.now(timezone.utc).isoformat()
        store["accounts"][discord_id] = account
        pending["status"] = "linked"
        pending["steam_id"] = steam_id
        store["pending"][token] = pending
        _steam_write_store_locked(store)
        return True, guild_id


async def _steam_grant_guild_role(guild_id, discord_id, nickname=None, provider="Gaming"):
    if not _bot or not _guild_config:
        return "unavailable"
    guild = _bot.get_guild(int(guild_id))
    if guild is None:
        return "unavailable"
    cfg = _guild_config(int(guild_id))
    member = guild.get_member(int(discord_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(discord_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return "member_missing"

    nickname_status = "nickname_unchanged"
    # Always synchronize the Discord server nickname to the verified gaming username.
    # Discord nicknames are limited to 32 characters.
    safe_nickname = str(nickname or "").strip()[:32]
    if not safe_nickname:
        nickname_status = "nickname_missing"
        print(f"[GAMING LINK] No username available for {provider} nickname in guild {guild_id}; Discord ID {discord_id}", flush=True)
    elif safe_nickname != (member.nick or ""):
        try:
            await member.edit(nick=safe_nickname, reason=f"{provider}-Konto erfolgreich verifiziert")
            nickname_status = "nickname_set"
            print(f"[GAMING LINK] Set {provider} nickname in guild {guild_id} for member {discord_id}", flush=True)
        except (discord.Forbidden, discord.HTTPException) as exc:
            status_code = getattr(getattr(exc, "response", None), "status", None)
            print(
                f"[GAMING LINK] Could not set nickname in guild {guild_id} for member {discord_id}: "
                f"{type(exc).__name__}, HTTP {status_code or 'unknown'}; check Manage Nicknames and role hierarchy",
                flush=True,
            )
            nickname_status = "nickname_failed"

    # Grant every configured gaming-verification role (supports old single-role settings too).
    configured_roles = cfg.get("verified_accounts_role_ids")
    if configured_roles is None:
        legacy_role = cfg.get("verified_accounts_role_id")
        configured_roles = [legacy_role] if legacy_role else []
    elif not isinstance(configured_roles, (list, tuple, set)):
        configured_roles = [configured_roles]
    if not configured_roles:
        role_result = "not_configured"
    else:
        roles_to_add = []
        invalid_roles = []
        already_had_roles = []
        for raw_role_id in configured_roles:
            try:
                role = guild.get_role(int(raw_role_id))
            except (TypeError, ValueError):
                role = None
            if role is None or role.is_default() or role.managed:
                invalid_roles.append(raw_role_id)
            elif role in member.roles:
                already_had_roles.append(role.id)
            else:
                roles_to_add.append(role)
        if roles_to_add:
            try:
                await member.add_roles(*roles_to_add, reason=f"{provider}-Konto erfolgreich über den offiziellen Anbieter verifiziert")
                role_result = "granted"
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"[GAMING LINK] Could not grant verification roles in guild {guild_id}: {type(exc).__name__}: {exc}", flush=True)
                role_result = "role_failed"
        elif invalid_roles:
            role_result = "invalid_role"
        elif already_had_roles:
            role_result = "already_has_role"
        else:
            role_result = "not_configured"

    # Make nickname failures visible instead of masking them with a successful role result.
    if nickname_status in {"nickname_failed", "nickname_missing"}:
        return nickname_status
    if nickname_status == "nickname_set":
        return "nickname_set"
    return role_result


@app.route("/gaming/steam/start")
def steam_link_start():
    token = request.args.get("token", "")
    if not token or len(token) > 128:
        abort(400, "Ungültiger oder fehlender Verknüpfungslink.")
    pending = _steam_get_pending(token)
    if not pending or pending.get("status") != "pending":
        return _render("Steam-Verknüpfung", '<section class="card"><h1>Link abgelaufen</h1><p>Dieser Steam-Link ist ungültig, abgelaufen oder wurde bereits verwendet. Starte die Verknüpfung erneut über Discord.</p></section>', 400)
    try:
        callback_uri, origin = _steam_callback_config()
    except ValueError as exc:
        return _render("Steam-Verknüpfung nicht eingerichtet", '<section class="card"><h1>Steam-Verknüpfung nicht eingerichtet</h1><p>' + html.escape(str(exc)) + '</p></section>', 503)
    return_to = callback_uri + "?" + urlencode({"token": token})
    params = {
        "openid.ns": _STEAM_OPENID_NS,
        "openid.mode": "checkid_setup",
        "openid.return_to": return_to,
        "openid.realm": origin + "/",
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return redirect(_STEAM_OPENID_ENDPOINT + "?" + urlencode(params), code=302)


@app.route("/gaming/steam/callback")
def steam_link_callback():
    token = request.args.get("token", "")
    if not token or len(token) > 128:
        abort(400, "Ungültiger oder fehlender Verknüpfungstoken.")
    pending = _steam_get_pending(token)
    if not pending or pending.get("status") != "pending":
        return _render("Steam-Verknüpfung", '<section class="card"><h1>Verknüpfung nicht möglich</h1><p>Der Link ist abgelaufen oder wurde bereits verwendet. Starte den Vorgang erneut über Discord.</p></section>', 400)
    try:
        callback_uri, origin = _steam_callback_config()
    except ValueError as exc:
        return _render("Steam-Verknüpfung nicht eingerichtet", '<section class="card"><h1>Steam-Verknüpfung nicht eingerichtet</h1><p>' + html.escape(str(exc)) + '</p></section>', 503)

    fields = {key: value for key, value in request.args.items() if key.startswith("openid.")}
    claimed_id = fields.get("openid.claimed_id", "")
    identity = fields.get("openid.identity", "")
    endpoint = urlparse(fields.get("openid.op_endpoint", ""))
    return_to = callback_uri + "?" + urlencode({"token": token})
    match = re.fullmatch(r"https?://steamcommunity\.com/openid/id/(\d{15,20})", claimed_id)
    signed_fields = set(fields.get("openid.signed", "").split(","))
    required_signed_fields = {"op_endpoint", "claimed_id", "identity", "return_to", "response_nonce", "assoc_handle"}
    if (
        fields.get("openid.ns") != _STEAM_OPENID_NS
        or fields.get("openid.mode") != "id_res"
        or fields.get("openid.return_to") != return_to
        or identity != claimed_id
        or not match
        or not required_signed_fields.issubset(signed_fields)
        or not fields.get("openid.sig")
        or not fields.get("openid.assoc_handle")
        or not fields.get("openid.response_nonce")
        or endpoint.scheme != "https"
        or endpoint.hostname != "steamcommunity.com"
        or endpoint.path.rstrip("/") not in {"/openid", "/openid/login"}
    ):
        return _render("Steam-Verknüpfung fehlgeschlagen", '<section class="card"><h1>Steam-Anmeldung konnte nicht bestätigt werden</h1><p>Die Rückgabe von Steam war ungültig. Bitte starte den Vorgang erneut über Discord.</p></section>', 400)

    claimed = _steam_claim_pending(token)
    if not claimed:
        return _render("Steam-Verknüpfung", '<section class="card"><h1>Link bereits verwendet</h1><p>Dieser Link wurde bereits verwendet oder ist abgelaufen. Starte den Vorgang erneut über Discord.</p></section>', 400)
    verification_fields = dict(fields)
    verification_fields["openid.mode"] = "check_authentication"
    try:
        response = requests.post(_STEAM_OPENID_ENDPOINT, data=verification_fields, timeout=12)
        response.raise_for_status()
        verified = bool(re.search(r"(?m)^is_valid:true\s*$", response.text.strip()))
    except requests.RequestException as exc:
        print(f"[STEAM LINK] OpenID verification request failed: {type(exc).__name__}", flush=True)
        _steam_set_pending_status(token, "failed")
        return _render("Steam-Verknüpfung fehlgeschlagen", '<section class="card"><h1>Steam ist gerade nicht erreichbar</h1><p>Die Bestätigung konnte nicht geprüft werden. Bitte starte den Vorgang erneut über Discord.</p></section>', 502)
    if not verified:
        _steam_set_pending_status(token, "failed")
        return _render("Steam-Verknüpfung fehlgeschlagen", '<section class="card"><h1>Steam-Anmeldung ungültig</h1><p>Steam konnte die Anmeldung nicht bestätigen. Bitte starte den Vorgang erneut über Discord.</p></section>', 400)

    steam_id = match.group(1)
    steam_username = _steam_profile_name(steam_id)
    saved, result = _steam_save_verified_account(token, steam_id, steam_username)
    if not saved:
        return _render("Steam-Verknüpfung fehlgeschlagen", '<section class="card"><h1>Verknüpfung nicht möglich</h1><p>' + html.escape(result) + '</p></section>', 409)
    guild_id = result
    role_status = "unavailable"
    if _bot and getattr(_bot, "loop", None) and _bot.loop.is_running():
        try:
            future = asyncio.run_coroutine_threadsafe(
                _steam_grant_guild_role(guild_id, pending["discord_id"], nickname=steam_username, provider="Steam"), _bot.loop
            )
            role_status = future.result(timeout=18)
        except Exception as exc:
            print(f"[STEAM LINK] Role assignment failed in guild {guild_id}: {type(exc).__name__}: {exc}", flush=True)
            role_status = "role_failed"
    if role_status == "nickname_failed":
        role_text = "Steam wurde verknüpft, aber Discord hat die Nickname-Änderung abgelehnt. Prüfe „Spitznamen verwalten“ und die Rollen-Hierarchie des Bots; Details stehen in den Railway-Logs."
    elif role_status == "nickname_missing":
        role_text = "Steam wurde verknüpft, aber IronWolf konnte keinen öffentlichen Steam-Profilnamen abrufen. Stelle dein Steam-Profil auf öffentlich und versuche es erneut."
    elif role_status == "nickname_set":
        role_text = "Dein Discord-Nickname wurde auf deinen Steam-Namen gesetzt."
    elif role_status in {"granted", "already_has_role"}:
        role_text = "Die Verifizierungsrolle ist korrekt. Der Nickname war bereits passend oder die Nickname-Automatik ist deaktiviert."
    elif role_status == "not_configured":
        role_text = "Das Steam-Konto ist gespeichert. Im Dashboard ist für diesen Server noch keine Verifizierungsrolle ausgewählt."
    else:
        role_text = "Das Steam-Konto wurde gespeichert, aber die Discord-Aktion konnte nicht vollständig ausgeführt werden. Prüfe Bot-Berechtigungen und Rollen-Hierarchie sowie die Railway-Logs."
    return _render(
        "Steam erfolgreich verknüpft",
        '<section class="card"><h1>✅ Steam erfolgreich verknüpft</h1><p>Deine Steam-ID <code>' +
        html.escape(steam_id) + '</code> wurde sicher deinem Discord-Konto zugeordnet.</p><p>' +
        html.escape(role_text) + '</p><p>Du kannst dieses Fenster jetzt schließen.</p></section>',
    )



_ROBLOX_AUTHORIZE_ENDPOINT = "https://apis.roblox.com/oauth/v1/authorize"
_ROBLOX_TOKEN_ENDPOINT = "https://apis.roblox.com/oauth/v1/token"
_ROBLOX_USERINFO_ENDPOINT = "https://apis.roblox.com/oauth/v1/userinfo"
_ROBLOX_LINK_STORE = data_path("roblox_account_links.json")
_ROBLOX_LINK_LOCK = threading.Lock()
_ROBLOX_LINK_TTL_SECONDS = 600


def _roblox_callback_config():
    client_id = _env("ROBLOX_CLIENT_ID")
    client_secret = _env("ROBLOX_CLIENT_SECRET")
    callback_uri = _env("ROBLOX_REDIRECT_URI")
    parsed = urlparse(callback_uri)
    if not client_id or not client_secret or (
        parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
        or parsed.query or parsed.fragment or parsed.path != "/gaming/roblox/callback"
    ):
        raise ValueError(
            "Roblox ist noch nicht konfiguriert. Prüfe ROBLOX_CLIENT_ID, ROBLOX_CLIENT_SECRET "
            "und ROBLOX_REDIRECT_URI in Railway. Die Redirect-URI muss exakt "
            "https://ironwolf-bot.up.railway.app/gaming/roblox/callback sein."
        )
    return client_id, client_secret, callback_uri


def _roblox_read_store_locked():
    try:
        value = json.loads(_ROBLOX_LINK_STORE.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            value.setdefault("pending", {})
            value.setdefault("accounts", {})
            if isinstance(value["pending"], dict) and isinstance(value["accounts"], dict):
                return value
    except (OSError, json.JSONDecodeError):
        pass
    return {"pending": {}, "accounts": {}}


def _roblox_write_store_locked(value):
    temp = _ROBLOX_LINK_STORE.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, _ROBLOX_LINK_STORE)


def _create_roblox_link_url(guild_id, discord_user_id):
    if not guild_id:
        raise ValueError("Roblox kann nur über einen Verifizierungsbutton innerhalb eines Discord Serverss verknüpft werden.")
    client_id, client_secret, callback_uri = _roblox_callback_config()
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _ROBLOX_LINK_LOCK:
        store = _roblox_read_store_locked()
        store["pending"] = {
            key: row for key, row in store["pending"].items()
            if isinstance(row, dict) and float(row.get("expires_at", 0) or 0) > now - 86400
        }
        store["pending"][token] = {
            "discord_id": str(discord_user_id), "guild_id": str(guild_id),
            "created_at": now, "expires_at": now + _ROBLOX_LINK_TTL_SECONDS, "status": "pending",
        }
        _roblox_write_store_locked(store)
    origin = f"https://{urlparse(callback_uri).netloc}"
    return origin + "/gaming/roblox/start?" + urlencode({"token": token})


def _roblox_claim_pending(token):
    now = time.time()
    with _ROBLOX_LINK_LOCK:
        store = _roblox_read_store_locked()
        row = store["pending"].get(token)
        if not isinstance(row, dict) or row.get("status") != "pending" or float(row.get("expires_at", 0) or 0) <= now:
            return None
        row["status"] = "processing"
        store["pending"][token] = row
        _roblox_write_store_locked(store)
        return dict(row)


def _roblox_set_pending_status(token, status):
    with _ROBLOX_LINK_LOCK:
        store = _roblox_read_store_locked()
        row = store["pending"].get(token)
        if isinstance(row, dict):
            row["status"] = status
            store["pending"][token] = row
            _roblox_write_store_locked(store)


def _roblox_save_verified_account(token, roblox_id, username):
    with _ROBLOX_LINK_LOCK:
        store = _roblox_read_store_locked()
        pending = store["pending"].get(token)
        if not isinstance(pending, dict) or pending.get("status") != "processing":
            return False, "Der Verknüpfungslink wurde bereits verwendet oder ist abgelaufen."
        discord_id = str(pending.get("discord_id", ""))
        guild_id = str(pending.get("guild_id", ""))
        for owner_id, account in store["accounts"].items():
            if isinstance(account, dict) and str(account.get("roblox_id")) == roblox_id and str(owner_id) != discord_id:
                pending["status"] = "rejected"
                store["pending"][token] = pending
                _roblox_write_store_locked(store)
                return False, "Dieses Roblox-Konto ist bereits mit einem anderen Discord-Konto verknüpft."
        existing = store["accounts"].get(discord_id)
        if isinstance(existing, dict) and str(existing.get("roblox_id")) != roblox_id:
            pending["status"] = "rejected"
            store["pending"][token] = pending
            _roblox_write_store_locked(store)
            return False, "Dein Discord-Konto ist bereits mit einem anderen Roblox-Konto verknüpft. Bitte wende dich an die Serveradministration."
        account = existing if isinstance(existing, dict) else {
            "discord_id": discord_id, "roblox_id": roblox_id,
            "linked_at": datetime.now(timezone.utc).isoformat(), "guild_ids": [],
        }
        account["roblox_id"] = roblox_id
        account["username"] = str(username)[:100]
        guild_ids = account.get("guild_ids", [])
        if not isinstance(guild_ids, list):
            guild_ids = []
        if guild_id not in [str(value) for value in guild_ids]:
            guild_ids.append(guild_id)
        account["guild_ids"] = guild_ids
        account["last_verified_at"] = datetime.now(timezone.utc).isoformat()
        store["accounts"][discord_id] = account
        pending["status"] = "linked"
        pending["roblox_id"] = roblox_id
        store["pending"][token] = pending
        _roblox_write_store_locked(store)
        return True, guild_id


@app.route("/gaming/roblox/start")
def roblox_link_start():
    token = request.args.get("token", "")
    if not token or len(token) > 128:
        abort(400, "Ungültiger oder fehlender Verknüpfungstoken.")
    with _ROBLOX_LINK_LOCK:
        row = _roblox_read_store_locked()["pending"].get(token)
        pending = dict(row) if isinstance(row, dict) else None
    if not pending or pending.get("status") != "pending" or float(pending.get("expires_at", 0) or 0) <= time.time():
        return _render("Roblox-Verknüpfung", '<section class="card"><h1>Link abgelaufen</h1><p>Starte die Verknüpfung erneut über Discord.</p></section>', 400)
    try:
        client_id, client_secret, callback_uri = _roblox_callback_config()
    except ValueError as exc:
        return _render("Roblox nicht eingerichtet", '<section class="card"><h1>Roblox nicht eingerichtet</h1><p>' + html.escape(str(exc)) + '</p></section>', 503)
    # The state token is opaque, one-time, and bound to the Discord user and guild.
    authorize_url = _ROBLOX_AUTHORIZE_ENDPOINT + "?" + urlencode({
        "client_id": client_id, "redirect_uri": callback_uri,
        "response_type": "code", "scope": "openid profile", "state": token,
    })
    return redirect(authorize_url, code=302)


@app.route("/gaming/roblox/callback")
def roblox_link_callback():
    token = request.args.get("state", "")
    if not token or len(token) > 128:
        abort(400, "Ungültiger oder fehlender Verknüpfungstoken.")
    if request.args.get("error"):
        return _render("Roblox-Anmeldung abgebrochen", '<section class="card"><h1>Anmeldung abgebrochen</h1><p>Du hast die Roblox-Verknüpfung abgebrochen. Starte sie erneut über Discord.</p></section>', 400)
    code = request.args.get("code", "")
    if not code or len(code) > 4096:
        abort(400, "Roblox hat keinen gültigen Autorisierungscode zurückgegeben.")
    try:
        client_id, client_secret, callback_uri = _roblox_callback_config()
    except ValueError as exc:
        return _render("Roblox nicht eingerichtet", '<section class="card"><h1>Roblox nicht eingerichtet</h1><p>' + html.escape(str(exc)) + '</p></section>', 503)
    pending = _roblox_claim_pending(token)
    if not pending:
        return _render("Roblox-Verknüpfung", '<section class="card"><h1>Link ungültig oder abgelaufen</h1><p>Starte die Verknüpfung erneut über Discord.</p></section>', 400)
    try:
        token_response = requests.post(
            _ROBLOX_TOKEN_ENDPOINT,
            data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                  "client_secret": client_secret, "redirect_uri": callback_uri},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
        token_response.raise_for_status()
        access_token = token_response.json().get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("Roblox token response had no access token")
        profile_response = requests.get(
            _ROBLOX_USERINFO_ENDPOINT,
            headers={"Authorization": "Bearer " + access_token},
            timeout=15,
        )
        profile_response.raise_for_status()
        profile = profile_response.json()
        subject = str(profile.get("sub", ""))
        username = profile.get("preferred_username") or profile.get("nickname") or profile.get("name") or ""
        if not re.fullmatch(r"\d{1,30}", subject):
            raise ValueError("Roblox userinfo returned an invalid subject")
    except (requests.RequestException, ValueError, json.JSONDecodeError) as exc:
        print(f"[ROBLOX LINK] OAuth verification failed: {type(exc).__name__}", flush=True)
        _roblox_set_pending_status(token, "failed")
        return _render("Roblox-Verknüpfung fehlgeschlagen", '<section class="card"><h1>Roblox-Anmeldung konnte nicht bestätigt werden</h1><p>Prüfe die OAuth-App und die exakt eingetragene Redirect-URI. Bitte starte den Vorgang erneut.</p></section>', 502)
    saved, result = _roblox_save_verified_account(token, subject, username)
    if not saved:
        return _render("Roblox-Verknüpfung fehlgeschlagen", '<section class="card"><h1>Verknüpfung nicht möglich</h1><p>' + html.escape(result) + '</p></section>', 409)
    guild_id = result
    role_status = "unavailable"
    if _bot and getattr(_bot, "loop", None) and _bot.loop.is_running():
        try:
            future = asyncio.run_coroutine_threadsafe(
                _steam_grant_guild_role(guild_id, pending["discord_id"], nickname=username, provider="Roblox"), _bot.loop
            )
            role_status = future.result(timeout=18)
        except Exception as exc:
            print(f"[ROBLOX LINK] Role assignment failed in guild {guild_id}: {type(exc).__name__}", flush=True)
            role_status = "role_failed"
    if role_status == "nickname_failed":
        role_text = "Roblox wurde verknüpft, aber Discord hat die Nickname-Änderung abgelehnt. Prüfe „Spitznamen verwalten“ und die Rollen-Hierarchie des Bots; Details stehen in den Railway-Logs."
    elif role_status == "nickname_missing":
        role_text = "Roblox wurde verknüpft, aber IronWolf hat keinen Roblox-Nutzernamen für die Nickname-Änderung erhalten. Prüfe die Roblox-Profilantwort und die Railway-Logs."
    elif role_status == "nickname_set":
        role_text = "Dein Discord-Nickname wurde auf deinen Roblox-Namen gesetzt."
    elif role_status in {"granted", "already_has_role"}:
        role_text = "Die Verifizierungsrolle ist korrekt. Der Nickname war bereits passend oder die Nickname-Automatik ist deaktiviert."
    elif role_status == "not_configured":
        role_text = "Das Roblox-Konto wurde gespeichert. Wähle im Dashboard eine Verifizierungsrolle aus."
    else:
        role_text = "Das Roblox-Konto wurde gespeichert, aber die Discord-Aktion konnte nicht vollständig ausgeführt werden. Prüfe Bot-Berechtigungen und Rollen-Hierarchie sowie die Railway-Logs."
    return _render(
        "Roblox erfolgreich verknüpft",
        '<section class="card"><h1>✅ Roblox erfolgreich verknüpft</h1><p>Dein Roblox-Konto <strong>' +
        html.escape(str(username) or subject) + '</strong> (ID <code>' + html.escape(subject) +
        '</code>) wurde deinem Discord-Konto zugeordnet.</p><p>' + html.escape(role_text) +
        '</p><p>Du kannst dieses Fenster jetzt schließen.</p></section>',
    )



class _GamingAccountVerifyView(discord.ui.View):
    """Persistent gaming provider buttons with defensive interaction handling."""
    def __init__(self, enabled_platforms):
        super().__init__(timeout=None)
        details = {
            "steam": ("🚂 Steam", discord.ButtonStyle.secondary),
            "roblox": ("🟥 Roblox", discord.ButtonStyle.danger),
        }
        enabled = set(enabled_platforms or ())
        for key, (label, style) in details.items():
            if key not in enabled:
                continue
            button = discord.ui.Button(
                label=label,
                style=style,
                custom_id="gaming_verify:" + key,
            )

            async def callback(interaction, provider=key):
                log_prefix = f"[GAMING VERIFY] provider={provider} user={interaction.user.id} guild={interaction.guild_id}"
                print(log_prefix + " interaction received", flush=True)
                try:
                    # Discord requires the interaction to be acknowledged within 3 seconds.
                    await interaction.response.defer(ephemeral=True, thinking=True)
                except Exception as exc:
                    print(log_prefix + f" defer failed: {type(exc).__name__}: {exc}", flush=True)
                    return

                try:
                    if provider == "roblox":
                        link_url = _create_roblox_link_url(interaction.guild_id, interaction.user.id)
                        message = (
                            "🔐 **Roblox sicher verknüpfen**\n"
                            "Öffne den Link und melde dich direkt bei Roblox an. "
                            "IronWolf fragt nur die Roblox-Profilidentität ab, niemals dein Passwort. "
                            "Der Link ist 10 Minuten gültig und einmalig.\n" + link_url
                        )
                    else:
                        link_url = _create_steam_link_url(interaction.guild_id, interaction.user.id)
                        message = (
                            "🔐 **Steam sicher verknüpfen**\n"
                            "Öffne diesen Link und melde dich direkt bei Steam an. "
                            "Dein Steam-Passwort wird niemals an IronWolf übermittelt. "
                            "Der Link ist 10 Minuten gültig und kann nur einmal verwendet werden.\n" + link_url
                        )
                    await interaction.followup.send(message, ephemeral=True)
                    print(log_prefix + " link created and sent", flush=True)
                except ValueError as exc:
                    print(log_prefix + f" configuration/input issue: {exc}", flush=True)
                    try:
                        await interaction.followup.send(str(exc), ephemeral=True)
                    except Exception as send_exc:
                        print(log_prefix + f" error response failed: {type(send_exc).__name__}: {send_exc}", flush=True)
                except Exception as exc:
                    print(log_prefix + f" link creation/send failed: {type(exc).__name__}: {exc}", flush=True)
                    try:
                        await interaction.followup.send(
                            "Der Verifizierungslink konnte gerade nicht erstellt werden. "
                            "Bitte versuche es später erneut oder kontaktiere das Serverteam.",
                            ephemeral=True,
                        )
                    except Exception as send_exc:
                        print(log_prefix + f" error response failed: {type(send_exc).__name__}: {send_exc}", flush=True)

            button.callback = callback
            self.add_item(button)


def _env(name):
    return (os.getenv(name) or "").strip()


def _oauth_ready():
    return all(_env(key) for key in ("DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET", "DASHBOARD_REDIRECT_URI"))


def _csrf_ok():
    supplied = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    return bool(supplied and expected and hmac.compare_digest(supplied, expected))


def _csrf_field():
    token = session.setdefault("csrf_token", secrets.token_urlsafe(32))
    return f'<input type="hidden" name="csrf_token" value="{html.escape(token, quote=True)}">'


def _page(title, body):
    logged_in = bool(session.get("access_token"))
    is_premium_admin = str(session.get("user_id", "")) == PREMIUM_ADMIN_ID
    custom_theme_css = ""
    match = re.match(r"^/(?:guild|team-management)/(\d+)", request.path)
    if match and _guild_config:
        try:
            theme_cfg = _guild_config(int(match.group(1)))
            raw_color = str(theme_cfg.get("dashboard_brand_color", "8B9DFF")).strip().lstrip("#")
            button_primary = str(theme_cfg.get("dashboard_button_primary", "438FD0")).strip().lstrip("#")
            button_secondary = str(theme_cfg.get("dashboard_button_secondary", "26364F")).strip().lstrip("#")
            button_danger = str(theme_cfg.get("dashboard_button_danger", "B83B52")).strip().lstrip("#")
            for color_value in (raw_color, button_primary, button_secondary, button_danger):
                if not re.fullmatch(r"[0-9a-fA-F]{6}", color_value):
                    raise ValueError("Invalid saved dashboard color")
            rgb = [int(raw_color[i:i + 2], 16) for i in (0, 2, 4)]
            custom_theme_css = (
                ":root{--accent:#" + raw_color + ";--accent2:#" + raw_color + ";"
                "--iw-btn-primary:#" + button_primary + ";--iw-btn-secondary:#" + button_secondary + ";"
                "--iw-btn-danger:#" + button_danger + ";}"
                ".card::before{background:linear-gradient(90deg,#" + raw_color + ",transparent)}"
                ".pill{background:rgba(" + ",".join(map(str, rgb)) + ",.12);"
                "border-color:rgba(" + ",".join(map(str, rgb)) + ",.35)}"
                "button:not(.secondary):not(.nav-logout-button),.button:not(.secondary){background:var(--iw-btn-primary)!important;color:#fff!important}"
                "button.secondary,.button.secondary{background:var(--iw-btn-secondary)!important;color:#fff!important}"
                "button.danger,.button.danger{background:var(--iw-btn-danger)!important;color:#fff!important}"
            )
        except Exception:
            custom_theme_css = ""
    home_motion_class = "iw-home-page" if request.path == "/" else ""
    home_motion_css = """
/* IRONWOLF // START PAGE LIVING BACKGROUND */
body.iw-home-page{isolation:isolate!important;background-color:#050b18!important;}
body.iw-home-page::after{content:"";position:fixed;inset:-22%;z-index:0;pointer-events:none;opacity:.82;background:radial-gradient(ellipse at 18% 28%,rgba(0,194,255,.2),transparent 25%),radial-gradient(ellipse at 78% 24%,rgba(72,91,255,.19),transparent 27%),radial-gradient(ellipse at 62% 78%,rgba(0,238,190,.11),transparent 24%),radial-gradient(ellipse at 28% 82%,rgba(25,112,255,.13),transparent 26%);background-size:140% 140%;animation:iwHomeAurora 24s ease-in-out infinite alternate;filter:blur(16px);}
body.iw-home-page::before{opacity:.55!important;animation:iwHomePulse 12s ease-in-out infinite alternate!important;}
body.iw-home-page nav.top-nav{z-index:1002!important;}
body.iw-home-page main{position:relative;z-index:1;}
body.iw-home-page main>*{position:relative;}
body.iw-home-page .hero{border-color:rgba(70,220,255,.38)!important;box-shadow:0 24px 80px rgba(0,0,0,.32),0 0 42px rgba(0,170,255,.09)!important;}
@keyframes iwHomeAurora{0%{transform:translate3d(-3%, -2%, 0) rotate(-4deg) scale(1);background-position:0% 40%;}50%{transform:translate3d(2%, 2%, 0) rotate(3deg) scale(1.06);background-position:65% 55%;}100%{transform:translate3d(4%, -1%, 0) rotate(7deg) scale(1.1);background-position:100% 35%;}}
@keyframes iwHomePulse{0%{opacity:.25;transform:scale(.98);}100%{opacity:.75;transform:scale(1.08);}}
@media(prefers-reduced-motion:reduce){body.iw-home-page::before,body.iw-home-page::after{animation:none!important;}}
""" if request.path == "/" else ""
    team_only_page = request.path.startswith("/team-management/") or request.path.endswith("/team-management")
    nav = (
        '<a class="skip-link" href="#main-content">Skip to content</a><nav class="top-nav" aria-label="Main navigation"><a href="/" class="brand-mark">🐺 IRONWOLF <span class="muted">/ TEAM MANAGEMENT</span></a>'
        + ('' if team_only_page else ('<a class="nav-server" href="/">🎮 Switch Server</a>' if logged_in else ''))
        + ('<a class="nav-server" href="/guild/' + match.group(1) + '?section=general">⚙️ Settings</a>' if logged_in and match and not team_only_page else '')
        + ('<a class="nav-server" href="/guild/' + match.group(1) + '/security-center">🛡️ Security Center</a>' if logged_in and match and not team_only_page else '')
        + ('<a class="nav-admin-premium" href="/premium">👑 Premium Admin</a>' if logged_in and is_premium_admin and not team_only_page else '')
        + ('<div class="cursor-controls"><label class="cursor-picker-label" for="iw-cursor-choice">✦ Cursor <select id="iw-cursor-choice" data-no-search aria-label="Cursor style"><option value="default">Standard-Cursor</option><option value="wolf">Alpha Wolf</option><option value="direwolf">Direwolf</option><option value="cyberwolf">Cyber Wolf</option><option value="skeleton">Phantom</option><option value="tree">Neon Forest</option><option value="flame">Inferno</option></select></label><label class="cursor-size-label" for="iw-cursor-size">Size <input id="iw-cursor-size" type="range" min="24" max="88" step="2" value="48" aria-label="Cursor-Größe"><output id="iw-cursor-size-value" for="iw-cursor-size">48 px</output></label></div>' if logged_in and not team_only_page else '')
        + ('<form class="nav-logout" method="post" action="/logout">' + _csrf_field() + '<button type="submit" class="nav-logout-button">Logout</button></form>' if logged_in and not team_only_page else ('<a href="/login">Login</a>' if not logged_in else ''))
        + '</nav>'
    )
    is_site_admin = str(session.get("user_id", "")) == "1493110334280564807"
    if is_site_admin and not team_only_page:
        nav = nav.replace('</nav>', '<a class="nav-server" href="/admin/website-statistics">📊 Website stats</a><a class="nav-server" href="/admin/system-modules">🧩 System modules</a></nav>')

    # Collect page-specific CSS in one place and convert inline styles into
    # reusable generated classes. Script contents are intentionally untouched.
    page_style_blocks = re.findall(r"<style\b[^>]*>(.*?)</style\s*>", body, flags=re.IGNORECASE | re.DOTALL)
    body = re.sub(r"<style\b[^>]*>.*?</style\s*>", "", body, flags=re.IGNORECASE | re.DOTALL)
    inline_style_classes = {}

    def _promote_inline_styles(fragment):
        def _replace_tag(match):
            tag = match.group(0)
            style_match = re.search(r"\sstyle\s*=\s*(\"|')(.*?)\1", tag, flags=re.IGNORECASE | re.DOTALL)
            if not style_match:
                return tag
            style_value = html.unescape(style_match.group(2)).strip()
            if not style_value:
                return tag[:style_match.start()] + tag[style_match.end():]
            class_name = inline_style_classes.get(style_value)
            if class_name is None:
                class_name = "iw-inline-" + str(len(inline_style_classes) + 1)
                inline_style_classes[style_value] = class_name
            tag = tag[:style_match.start()] + tag[style_match.end():]
            class_match = re.search(r"\sclass\s*=\s*(\"|')(.*?)\1", tag, flags=re.IGNORECASE | re.DOTALL)
            if class_match:
                existing = class_match.group(2).strip()
                combined = (existing + " " + class_name).strip()
                tag = tag[:class_match.start(2)] + html.escape(combined, quote=True) + tag[class_match.end(2):]
            else:
                insert_at = tag.rfind(">")
                if tag[:insert_at].rstrip().endswith("/"):
                    insert_at = tag[:insert_at].rfind("/")
                tag = tag[:insert_at] + ' class="' + class_name + '"' + tag[insert_at:]
            return tag

        return re.sub(r"<[a-z][^<>]*>", _replace_tag, fragment, flags=re.IGNORECASE | re.DOTALL)

    body_parts = re.split(r"(<script\b[\s\S]*?</script\s*>)", body, flags=re.IGNORECASE)
    for part_index in range(0, len(body_parts), 2):
        body_parts[part_index] = _promote_inline_styles(body_parts[part_index])
    body = "".join(body_parts)

    page_styles_css = "\n".join(page_style_blocks)
    if inline_style_classes:
        page_styles_css += "\n" + "\n".join(
            "." + class_name + "{" + style_value + "}"
            for style_value, class_name in inline_style_classes.items()
        )
    page_styles_css += """
.iw-site-corner{position:fixed;right:16px;bottom:16px;z-index:1100;display:flex;flex-direction:column;align-items:stretch;gap:5px;width:min(175px,calc(100vw - 28px))}
.iw-site-corner a{display:flex;justify-content:center;align-items:center;gap:5px;width:100%;min-height:28px;margin:0;padding:5px 8px;border:1px solid rgba(139,157,255,.3);border-radius:7px;font-size:10px;font-weight:800;text-decoration:none;cursor:pointer}
.iw-copyright-toggle{background:#1b263d;color:#e5e7eb}
.iw-site-corner .iw-corner-invite{background:linear-gradient(110deg,#5865f2,#7c83ff);border-color:transparent;color:#fff}
.iw-site-corner a:hover{transform:translateY(-1px);filter:brightness(1.12)}
@media(max-width:600px){.iw-site-corner{right:10px;bottom:10px;width:160px}}
"""

    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · IronWolf</title>
<style>
:root{{--bg:#080b12;--panel:#101725;--panel2:#151f30;--text:#f2f5fb;--muted:#98a7bd;--accent:#72c7ff;--accent2:#b7e5ff;--border:rgba(154,177,211,.17);--shadow:0 22px 70px rgba(0,0,0,.34);--glow:rgba(91,141,255,.14);}}
*{{box-sizing:border-box}}html{{scroll-behavior:smooth;scroll-padding-top:100px}}
body{{margin:0;background:radial-gradient(ellipse at 5% 0%,rgba(91,141,255,.16),transparent 34%),radial-gradient(ellipse at 94% 4%,rgba(114,199,255,.13),transparent 28%),linear-gradient(180deg,#0b1020 0%,var(--bg) 58%,#070910 100%);color:var(--text);font:15px/1.7 Inter,ui-sans-serif,system-ui,-apple-system,sans-serif;min-height:100vh}}nav{{position:sticky;top:0;z-index:10;display:flex;gap:18px;align-items:center;padding:14px max(20px,calc((100vw - 1240px)/2));border-bottom:1px solid rgba(154,177,211,.15);background:rgba(8,11,18,.82);backdrop-filter:blur(22px);box-shadow:0 8px 35px rgba(0,0,0,.16)}}.top-nav{{flex-wrap:nowrap;gap:10px;overflow-x:auto;white-space:nowrap;scrollbar-width:thin}}.top-nav .brand-mark{{flex:0 0 auto;margin-right:auto}}.top-nav a.nav-server{{flex:0 0 auto;padding:7px 10px;font-size:13px}}.top-nav .nav-logout{{flex:0 0 auto;margin:0}}.top-nav .nav-logout-button{{padding:7px 10px;border:1px solid var(--border);border-radius:11px;background:linear-gradient(145deg,rgba(255,255,255,.055),rgba(255,255,255,.015));color:var(--text);font-weight:800;cursor:pointer}}
nav a:first-child{{font-weight:1000;font-size:19px;letter-spacing:1.4px;text-decoration:none;color:var(--text);text-shadow:0 0 22px rgba(91,141,255,.35)}}nav a:first-child::first-letter{{color:var(--accent)}}nav span{{flex:1}}nav a:not(:first-child){{padding:8px 13px;border:1px solid var(--border);border-radius:11px;text-decoration:none;font-weight:800;background:linear-gradient(145deg,rgba(255,255,255,.055),rgba(255,255,255,.015));transition:transform .18s,border-color .18s,box-shadow .18s}}nav a:not(:first-child):hover{{transform:translateY(-2px);border-color:rgba(114,199,255,.7);box-shadow:0 0 20px rgba(91,141,255,.12);color:var(--accent)}}nav a.nav-server{{background:linear-gradient(120deg,rgba(91,141,255,.2),rgba(114,199,255,.12));border-color:rgba(125,161,231,.42);color:#e9f0ff}}a{{color:var(--accent);text-underline-offset:4px}}
main{{max-width:1240px;margin:42px auto;padding:0 24px 54px}}main>p:last-child{{border-top:1px solid var(--border);padding-top:18px;margin-top:38px}}h1,h2,h3{{line-height:1.22;letter-spacing:-.4px}}h1{{font-size:clamp(30px,4vw,46px);margin:0 0 12px;font-weight:950;letter-spacing:-1px}}h2{{font-size:21px;margin:0 0 13px;font-weight:850}}h3{{font-size:14px;margin:22px 0 9px;color:var(--accent);text-transform:uppercase;letter-spacing:1px}}main>p.muted{{margin-top:0;margin-bottom:26px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:22px;align-items:start}}.grid>.card,.grid>div>.card{{margin:0 0 20px}}
.dashboard-metrics{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr));gap:12px;margin:18px 0 26px}}.dashboard-metric{{border:1px solid var(--border);border-radius:14px;padding:16px;background:rgba(13,20,34,.82);min-width:0}}.dashboard-metric strong{{display:block;font-size:25px;line-height:1.25;color:var(--accent2);overflow-wrap:anywhere}}.dashboard-metric span{{display:block;color:var(--muted);font-size:12px;font-weight:750;margin-top:5px}}.dashboard-group-title{{margin:28px 0 10px;font-size:17px}}.dashboard-card{{display:block;text-decoration:none;min-height:145px}}.dashboard-card h2{{font-size:18px;margin-top:4px}}.dashboard-card p{{margin-bottom:12px}}.dashboard-card .card-link{{font-weight:850;font-size:13px}}
.card{{background:linear-gradient(145deg,rgba(19,28,44,.94),rgba(12,17,29,.97));border:1px solid var(--border);border-radius:20px;padding:25px;margin:20px 0;box-shadow:var(--shadow);min-width:0;position:relative;overflow:hidden;backdrop-filter:blur(14px)}}.card::before{{content:"";position:absolute;inset:0 0 auto;height:2px;background:linear-gradient(90deg,var(--accent),#7e9ee9 42%,transparent);opacity:.9}}.card::after{{content:"";position:absolute;right:-90px;top:-115px;width:190px;height:190px;border-radius:50%;background:var(--glow);filter:blur(18px);pointer-events:none}}.card h1{{margin-bottom:14px}}.card p{{color:var(--muted)}}.card ul{{padding-left:22px;color:var(--muted)}}.card li{{padding:3px 0}}
.grid>a.card{{transition:transform .2s ease,border-color .2s ease,box-shadow .2s ease}}.grid>a.card:hover{{transform:translateY(-4px);border-color:rgba(114,199,255,.45);box-shadow:0 28px 75px rgba(0,0,0,.4)}}
label{{display:block;font-weight:750;margin:15px 0 7px;color:#e1e8f3}}input[type=text],input[type=password],input[type=search],select,textarea{{width:100%;padding:12px 14px;border:1px solid rgba(154,177,211,.23);border-radius:12px;background:rgba(5,9,17,.78);color:var(--text);font:inherit;outline:none;transition:border-color .18s,box-shadow .18s,background .18s}}input:focus,select:focus,textarea:focus{{border-color:rgba(114,199,255,.75);background:#0b1120;box-shadow:0 0 0 4px rgba(114,199,255,.1)}}textarea{{min-height:110px;resize:vertical}}input::placeholder,textarea::placeholder{{color:#718099}}
button,.button{{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:1px solid rgba(255,255,255,.12);border-radius:12px;padding:11px 17px;background:linear-gradient(125deg,#9cddff,#438fd0);color:#07111e;font:inherit;font-weight:900;cursor:pointer;text-decoration:none;margin-top:15px;box-shadow:0 8px 24px rgba(201,148,62,.13);transition:transform .16s,filter .16s,box-shadow .16s}}button:hover,.button:hover{{transform:translateY(-2px);filter:brightness(1.07);box-shadow:0 12px 28px rgba(201,148,62,.2)}}button.secondary,.button.secondary{{background:rgba(30,43,63,.8);border-color:var(--border);color:var(--text);box-shadow:none}}button.secondary:hover,.button.secondary:hover{{border-color:rgba(114,199,255,.5);color:var(--accent)}}button:focus-visible,.button:focus-visible,a:focus-visible{{outline:2px solid var(--accent);outline-offset:4px}}
.muted,small{{color:var(--muted)}}.pill{{display:inline-flex;align-items:center;gap:7px;padding:5px 11px;border-radius:999px;background:rgba(114,199,255,.09);border:1px solid rgba(114,199,255,.25);color:#b7e5ff;font-size:10px;font-weight:900;letter-spacing:1.25px;text-transform:uppercase}}
.row{{display:flex;gap:14px;align-items:center;justify-content:space-between;border-bottom:1px solid rgba(154,177,211,.12);padding:13px 0}}.row:last-child{{border:0}}.row strong{{overflow-wrap:anywhere}}.check{{display:flex;gap:9px;align-items:center;flex-shrink:0}}.check label{{margin:0;font-weight:650;color:var(--muted)}}.check input{{width:18px;height:18px;accent-color:var(--accent);cursor:pointer}}
.notice{{padding:16px 18px;border-radius:14px;background:linear-gradient(110deg,rgba(91,141,255,.08),rgba(114,199,255,.055));border:1px solid rgba(154,177,211,.2);margin:19px 0;color:#dce6f5}}code{{overflow-wrap:anywhere;background:#080d17;border:1px solid var(--border);border-radius:7px;padding:3px 6px;font-size:.92em}}form{{margin-top:12px}}form button{{width:auto}}.card form>button{{margin-top:20px}}select{{cursor:pointer;appearance:none;-webkit-appearance:none;padding-right:42px;background-color:#0c1322;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 24 24' fill='none' stroke='%23aebaff' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 14px center;background-size:16px}}select option{{background:#111827;color:#f3f6fc}}select optgroup{{background:#111827;color:#aebaff}}select[multiple]{{appearance:auto;-webkit-appearance:auto;padding-right:12px;background-image:none}}
.section-nav{{display:flex;flex-wrap:wrap;gap:9px;margin:20px 0 25px;padding:12px;background:rgba(12,18,30,.7);border:1px solid var(--border);border-radius:16px}}.section-nav a{{display:inline-flex;padding:8px 12px;border-radius:10px;text-decoration:none;font-size:13px;font-weight:800;background:rgba(255,255,255,.025);border:1px solid transparent;transition:background .15s,border-color .15s}}.section-nav a:hover{{border-color:rgba(114,199,255,.4);background:rgba(114,199,255,.07)}}section[id]{{scroll-margin-top:100px}}
.command-groups{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:14px;align-items:start}}.command-group{{border:1px solid var(--border);background:rgba(7,12,21,.5);border-radius:15px;padding:14px;min-width:0}}.command-group h3{{margin:2px 0 10px;padding-bottom:10px;border-bottom:1px solid var(--border)}}.command-group .row{{gap:8px;padding:10px 0}}.command-group .row strong{{font-size:13px;overflow-wrap:anywhere}}.command-group .check label{{font-size:12px}}
@media(max-width:650px){{nav{{padding:12px 15px;gap:10px}}nav a:first-child{{font-size:15px}}main{{margin:25px auto;padding:0 14px 34px}}.card{{padding:19px;border-radius:16px}}.row{{align-items:flex-start}}.section-nav{{gap:6px;padding:9px}}.section-nav a{{font-size:12px;padding:7px 9px}}button,.button{{max-width:100%;white-space:normal}}}}
\n/* Gaming HUD look */\nbody{{background-image:radial-gradient(ellipse at 12% 0%,rgba(47,112,255,.22),transparent 35%),radial-gradient(ellipse at 90% 12%,rgba(0,255,190,.075),transparent 28%),linear-gradient(180deg,#080d19 0%,#070a12 62%,#04060b 100%)}}\n.card{{border-radius:16px;border-color:rgba(103,143,208,.22);background:linear-gradient(145deg,rgba(16,27,48,.96),rgba(8,14,26,.98));box-shadow:0 16px 45px rgba(0,0,0,.38),inset 0 1px 0 rgba(255,255,255,.025)}}\n.card::before{{height:3px;background:linear-gradient(90deg,#53a0ff,#438fd0,#72c7ff,transparent)}}\n.pill{{background:rgba(62,133,255,.12);border-color:rgba(83,160,255,.32);color:#a9d0ff;letter-spacing:1.4px}}\nh1{{text-shadow:0 0 34px rgba(65,129,255,.16)}}\n.button{{background:linear-gradient(120deg,#73b7ff,#9b8cff 55%,#64efd0);color:#07111e;border:0;box-shadow:0 8px 26px rgba(72,136,255,.18)}}\n.button:hover,button:hover{{box-shadow:0 10px 30px rgba(72,136,255,.27)}}\ninput[type=file]{{width:100%;padding:12px;border:1px dashed rgba(103,164,255,.45);border-radius:12px;background:rgba(32,66,112,.12);color:var(--text)}}\n@media(max-width:760px){{nav{{flex-wrap:wrap}}nav span{{display:none}}nav a:first-child{{width:100%}}}}
/* Dashboard layout: persistent module sidebar with a focused content area */
@media(min-width:900px){{
 body{{padding-left:246px}}
 nav:not(.module-nav){{position:sticky;top:0;inset:auto;width:100%;height:auto;overflow-x:auto;overflow-y:hidden;display:flex;flex-direction:row;flex-wrap:nowrap;align-items:center;gap:8px;padding:11px 22px;background:rgba(11,16,32,.96);border-right:0;border-bottom:1px solid var(--border);box-shadow:0 4px 18px rgba(0,0,0,.12)}}
 nav:not(.module-nav) a:first-child{{width:auto;padding:7px 10px;margin:0 auto 0 0;border:0;font-size:16px}}
 nav:not(.module-nav) a:not(:first-child){{display:inline-flex;width:auto;min-height:34px;padding:7px 10px;border:1px solid transparent;border-radius:9px;background:transparent;font-size:12px;box-shadow:none;transform:none}}
 nav:not(.module-nav) .nav-logout{{margin:0;padding:0;border:0}}
 .module-nav{{position:fixed;z-index:9;inset:64px auto 0 0;width:246px;height:calc(100vh - 64px);overflow-y:auto;overflow-x:hidden;display:flex;flex-direction:column;align-items:stretch;gap:4px;flex-wrap:nowrap;margin:0;padding:16px 12px;border:0;border-right:1px solid var(--border);border-radius:0;background:rgba(10,15,29,.98)}}
 .module-nav-title{{padding:7px 10px 10px}}
 .module-nav-group-title{{padding:13px 10px 5px;margin-top:8px;border-top:1px solid var(--border);color:#aebaff;font-size:11px;font-weight:900;letter-spacing:1px;text-transform:uppercase}}
 .module-nav-link{{width:100%;min-height:36px;white-space:normal}}
 main{{max-width:1440px;margin:30px auto;padding:0 34px 52px}}
}}
@media(max-width:899px){{
 body{{padding-left:0}}
 nav:not(.module-nav){{position:sticky;inset:auto;width:auto;height:auto;overflow-x:auto;overflow-y:hidden;flex-direction:row;flex-wrap:nowrap;align-items:center;padding:11px 14px}}
 nav:not(.module-nav) a:first-child{{width:auto;min-width:max-content;padding-bottom:0;margin-bottom:0}}
 nav:not(.module-nav) .nav-logout{{margin:0}}
 .module-nav{{position:relative;width:100%;height:auto;max-height:220px;overflow-x:auto;overflow-y:hidden;flex-direction:row;align-items:center;flex-wrap:nowrap;margin:0 0 18px;padding:10px;border:1px solid var(--border);border-radius:13px}}
 .module-nav-link{{width:auto;white-space:nowrap}}
 .module-search-label,.module-nav-search{{flex:0 0 100%}}
 .module-nav-list{{flex-direction:row;flex-wrap:wrap;gap:4px;min-width:100%}}
}}
\n@media(prefers-reduced-motion:reduce){{*,*::before,*::after{{scroll-behavior:auto!important;transition:none!important;animation:none!important}}}}
/* GalaxyBot-inspired clean module dashboard */
:root{{--bg:#0b1020;--panel:#111827;--panel2:#182235;--text:#f3f6fc;--muted:#9caec5;--accent:#8b9dff;--accent2:#c7d0ff;--border:rgba(163,177,211,.15);--shadow:0 12px 34px rgba(0,0,0,.22);--glow:rgba(139,157,255,.10)}}
body{{background:radial-gradient(ellipse at 50% -12%,rgba(105,123,255,.12),transparent 48%),#0b1020;font-size:14px;line-height:1.65}}
nav{{gap:10px;padding-top:11px;padding-bottom:11px;background:rgba(11,16,32,.92);border-bottom:1px solid var(--border);box-shadow:0 4px 18px rgba(0,0,0,.12)}}
nav a:first-child{{font-size:16px;letter-spacing:.8px;text-shadow:none}}
nav a:not(:first-child){{padding:7px 11px;border-radius:9px;background:transparent;border-color:transparent;font-size:13px;box-shadow:none}}
nav a:not(:first-child):hover{{background:rgba(139,157,255,.09);border-color:rgba(139,157,255,.22);box-shadow:none;color:#d7ddff}}
main{{max-width:1180px;margin:30px auto;padding:0 22px 48px}}
h1{{font-size:clamp(28px,3.3vw,38px);letter-spacing:-.8px;text-shadow:none}}
h2{{font-size:19px;letter-spacing:-.2px}}
h3{{font-size:12px;letter-spacing:.8px;color:#aebaff}}
.card{{border-radius:14px;padding:22px;margin:16px 0;background:#111827;border-color:var(--border);box-shadow:0 8px 24px rgba(0,0,0,.16);backdrop-filter:none}}
.card::before{{height:1px;background:linear-gradient(90deg,rgba(139,157,255,.6),rgba(139,157,255,0));opacity:.65}}
.card::after{{display:none}}
.card p{{color:#aab7ca}}
.grid{{gap:15px}}
.grid>.card,.grid>div>.card{{margin:0 0 15px}}
.grid>a.card{{min-height:132px;transition:transform .16s,border-color .16s,background .16s}}
.grid>a.card:hover{{transform:translateY(-2px);border-color:rgba(139,157,255,.42);background:#151e30;box-shadow:0 12px 28px rgba(0,0,0,.22)}}
.dashboard-metric{{background:#111827;border-color:var(--border);border-radius:12px}}
.dashboard-metric strong{{color:#d0d6ff;font-size:23px}}
.dashboard-group-title{{margin:26px 0 11px;font-size:16px;font-weight:850}}
.pill{{background:rgba(139,157,255,.09);border-color:rgba(139,157,255,.23);color:#c7ceff;letter-spacing:.9px}}
button,.button{{border-radius:9px;padding:10px 15px;background:#818cf8;color:#0b1020;box-shadow:none;font-size:13px}}
.button:hover,button:hover{{background:#a5b4fc;box-shadow:none;filter:none}}
button.secondary,.button.secondary{{background:#1b2639;border-color:var(--border);color:#e4e9f5}}
button.secondary:hover,.button.secondary:hover{{background:#24314a;border-color:rgba(139,157,255,.4);color:#fff}}
input[type=text],input[type=password],select,textarea{{border-radius:9px;background:#0c1322;border-color:rgba(163,177,211,.2);padding:11px 12px}}
input:focus,select:focus,textarea:focus{{border-color:#818cf8;box-shadow:0 0 0 3px rgba(129,140,248,.12)}}
label{{font-size:13px;margin:13px 0 6px}}
.row{{border-color:rgba(163,177,211,.11)}}
.notice{{border-radius:10px}}
table{{border-collapse:collapse;width:100%;overflow:hidden;border-radius:10px}}
th,td{{border-color:var(--border);padding:10px 12px}}
@media(max-width:760px){{main{{margin:20px auto;padding:0 14px 34px}}.card{{padding:17px;border-radius:12px}}nav{{gap:6px}}nav a:not(:first-child){{font-size:12px;padding:6px 8px}}}}
.select-search-wrap{{margin:8px 0 7px;position:relative}}
.select-search-wrap input{{width:100%;padding:9px 12px 9px 36px;border:1px solid var(--border);border-radius:9px;background:#0c1322;color:var(--text);font:inherit;font-size:13px}}
.select-search-wrap:before{{content:"⌕";position:absolute;left:12px;top:3px;color:var(--muted);font-size:21px;pointer-events:none}}
.select-search-count{{display:block;color:var(--muted);font-size:11px;margin:3px 2px 7px}}
.role-picker{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,230px),1fr));gap:8px;margin-top:10px}}
.role-option{{display:flex;align-items:center;gap:10px;padding:10px 12px;margin:0;border:1px solid var(--border);border-radius:10px;background:rgba(255,255,255,.02);cursor:pointer;font-size:13px;min-width:0;overflow-wrap:anywhere}}
.role-option:hover{{border-color:rgba(139,157,255,.42);background:rgba(139,157,255,.06)}}
.role-option input{{width:17px;height:17px;flex-shrink:0;accent-color:#818cf8}}
.role-option[hidden]{{display:none}}
.role-picker-tools{{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:8px 0}}
.role-picker-tools button{{margin:0;padding:7px 10px}}
.selection-summary{{font-size:12px;color:var(--muted);margin-left:auto}}
/* Professional navigation, accessibility and responsive layouts */
nav{{flex-wrap:wrap;row-gap:8px;column-gap:8px;min-height:62px}}
nav .brand-mark{{margin-right:auto;white-space:nowrap}}
nav .nav-logout{{display:inline-flex;margin:0}}
nav .nav-logout input{{display:none}}
nav .nav-logout-button{{margin:0;padding:7px 11px;border-radius:9px;background:transparent;border:1px solid transparent;color:var(--text);font:inherit;font-size:12px;font-weight:800;box-shadow:none}}
nav .nav-logout-button:hover{{background:rgba(139,157,255,.09);border-color:rgba(139,157,255,.22);color:#fff;transform:none;box-shadow:none}}
nav a:not(:first-child){{font-size:12px;line-height:1.35;white-space:nowrap}}
nav a.nav-download{{background:rgba(129,140,248,.12);border-color:rgba(129,140,248,.28);color:#d8dcff}}
nav a:focus-visible,.skip-link:focus{{outline:2px solid var(--accent);outline-offset:3px}}
.skip-link{{position:fixed;z-index:100;top:8px;left:8px;padding:10px 14px;border-radius:9px;background:#fff;color:#111827;font-weight:800;transform:translateY(-150%)}}
.skip-link:focus{{transform:translateY(0)}}
main{{min-width:0}}
input[type=email],input[type=number],input[type=date],input[type=time],input[type=search],input[type=url],input[type=tel]{{width:100%;max-width:100%;padding:11px 12px;border:1px solid rgba(163,177,211,.2);border-radius:9px;background:#0c1322;color:var(--text);font:inherit}}
input[type=checkbox],input[type=radio]{{accent-color:#818cf8}}
button:disabled,button[disabled],.button[aria-disabled=true]{{opacity:.55;cursor:not-allowed;transform:none;box-shadow:none}}
button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{{outline:2px solid var(--accent);outline-offset:2px}}
.card,.grid,.command-group,.dashboard-metric{{min-width:0}}
table{{display:block;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch}}
th{{text-align:left;font-size:12px;color:#c7ceff;white-space:nowrap}}
td{{vertical-align:top;overflow-wrap:anywhere}}
@media(max-width:760px){{nav{{position:sticky;gap:6px;padding:10px 12px}}nav .brand-mark{{width:100%;margin:0 0 2px}}nav a:not(:first-child){{font-size:11px;padding:6px 8px}}}}
@media(max-width:420px){{nav a:not(:first-child){{white-space:normal;flex:1 1 auto;text-align:center}}main{{padding-left:12px;padding-right:12px}}}}
/* IronWolf signature look: editorial hero, clean metrics and grouped module cards */
.iw-hero{{padding:34px 38px;margin:8px 0 20px;border:1px solid rgba(139,157,255,.24);border-radius:22px;background:radial-gradient(ellipse at 85% 20%,rgba(99,102,241,.25),transparent 38%),linear-gradient(125deg,#111b32,#15182b 60%,#20182d);box-shadow:0 18px 55px rgba(0,0,0,.2)}}
.iw-hero h1{{font-size:clamp(28px,4vw,42px);margin:10px 0 6px;letter-spacing:-.04em}}.iw-hero p{{color:#c4cbe0;margin:0 0 12px}}.iw-hero small,.iw-kicker{{font-size:10px;letter-spacing:.16em;color:#aeb9ff;font-weight:900}}
.iw-metrics{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:11px;margin:0 0 32px}}.iw-metrics>div{{padding:15px 17px;border:1px solid var(--border);border-radius:14px;background:rgba(255,255,255,.025)}}.iw-metrics small,.iw-metrics strong{{display:block}}.iw-metrics small{{color:var(--muted);font-size:11px}}.iw-metrics strong{{font-size:25px;margin-top:5px}}
.iw-section{{margin:0 0 34px}}.iw-heading{{display:flex;justify-content:space-between;align-items:flex-end;gap:14px;margin:0 0 14px}}.iw-heading h2{{font-size:21px;margin:5px 0}}.iw-heading p,.iw-category-subtitle{{color:var(--muted);font-size:12px;margin:0}}.iw-heading>a{{font-size:12px;color:#b9c2ff;font-weight:800;white-space:nowrap}}
.iw-card-grid{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}}.iw-module-card,.iw-popular-card{{display:flex;align-items:center;gap:14px;min-width:0;min-height:116px;padding:18px;border:1px solid var(--border);border-radius:13px;background:rgba(9,14,27,.34);color:var(--text);text-decoration:none;transition:transform .16s,border-color .16s,background .16s}}.iw-popular-card{{border-color:rgba(139,157,255,.22);background:linear-gradient(135deg,rgba(99,102,241,.11),rgba(255,255,255,.025))}}.iw-module-card:hover,.iw-popular-card:hover{{transform:translateY(-2px);border-color:rgba(139,157,255,.5);background:rgba(99,102,241,.09)}}.iw-icon{{display:grid;place-items:center;flex:0 0 48px;height:48px;border-radius:13px;background:rgba(139,157,255,.12);font-size:24px}}.iw-module-card>span:nth-child(2),.iw-popular-card>span:nth-child(2){{flex:1;min-width:0}}.iw-module-card strong,.iw-module-card small,.iw-popular-card strong,.iw-popular-card small{{display:block}}.iw-module-card strong,.iw-popular-card strong{{font-size:15px}}.iw-module-card small,.iw-popular-card small{{margin-top:6px;color:var(--muted);font-size:12px;line-height:1.5}}.iw-arrow{{color:#aeb9ff}}
.iw-category{{margin:0 0 22px;padding:20px;border:1px solid var(--border);border-radius:17px;background:linear-gradient(145deg,rgba(255,255,255,.025),rgba(255,255,255,.008))}}.iw-category>h2{{font-size:18px;margin:0 0 4px}}.iw-category-subtitle{{margin-bottom:15px}}
.module-nav{{display:flex;align-items:center;gap:7px;flex-wrap:nowrap;overflow-x:auto;margin:0 0 18px;padding:10px;border:1px solid var(--border);border-radius:13px;background:rgba(9,14,27,.72);scrollbar-width:thin}}
.module-nav-title{{flex:0 0 auto;padding:0 7px;color:var(--muted);font-size:10px;font-weight:900;letter-spacing:.12em}}
.module-search-label{{margin:4px 8px 0;color:var(--muted);font-size:11px;font-weight:800}}
.module-nav-search{{width:calc(100% - 16px)!important;margin:0 8px 8px;padding:9px 11px!important;font-size:13px!important}}
.module-nav-list{{display:flex;flex-direction:column;gap:4px;width:100%}}
.module-nav-link[hidden]{{display:none!important}}
.module-nav-link{{flex:0 0 auto;display:inline-flex;align-items:center;min-height:34px;padding:7px 10px;border:1px solid transparent;border-radius:8px;color:var(--muted);font-size:12px;font-weight:700;text-decoration:none;white-space:nowrap}}
.module-nav-link:hover{{color:var(--text);background:rgba(139,157,255,.08);border-color:var(--border)}}
.module-nav-link.is-active{{color:#fff;background:rgba(129,140,248,.18);border-color:rgba(139,157,255,.4)}}
@media(max-width:1000px){{.iw-card-grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}.iw-module-card,.iw-popular-card{{min-height:104px}}}}@media(max-width:650px){{.iw-hero{{padding:24px 19px}}.iw-metrics{{grid-template-columns:repeat(2,minmax(0,1fr))}}.iw-card-grid{{grid-template-columns:1fr}}.iw-category{{padding:15px}}.iw-heading{{align-items:flex-start}}}}


/* Admin shortcut and refreshed neon cursor */
nav .nav-admin-premium{{display:inline-flex;align-items:center;justify-content:center;min-height:38px;padding:8px 13px;border:1px solid rgba(255,205,112,.55)!important;border-radius:11px;background:linear-gradient(120deg,rgba(255,190,75,.2),rgba(139,157,255,.2))!important;color:#ffe6a6!important;font-weight:950!important;box-shadow:0 0 18px rgba(255,184,77,.13),inset 0 0 14px rgba(255,220,140,.06);animation:adminHalo 3s ease-in-out infinite}}
nav .nav-admin-premium:hover{{transform:translateY(-2px) scale(1.025)!important;box-shadow:0 0 25px rgba(255,190,75,.3)!important}}
@keyframes adminHalo{{0%,100%{{box-shadow:0 0 12px rgba(255,184,77,.12)}}50%{{box-shadow:0 0 23px rgba(255,184,77,.28)}}}}
#iw-animated-cursor{{width:42px!important;height:42px!important;transform:translate(-7px,-7px)!important;filter:drop-shadow(0 0 10px rgba(105,190,255,.7))!important}}
#iw-animated-cursor:before{{content:"";position:absolute;inset:2px;border:1px solid rgba(130,205,255,.75);border-radius:50%;box-shadow:0 0 12px rgba(91,177,255,.6),inset 0 0 9px rgba(91,177,255,.22);animation:cursorOrbit 2.8s linear infinite}}
#iw-animated-cursor:after{{content:"";position:absolute;inset:-5px;border:1px dashed rgba(169,148,255,.7);border-radius:50%;animation:cursorOrbit 5s linear infinite reverse}}
#iw-animated-cursor svg{{position:relative;z-index:1;width:35px!important;height:35px!important;margin:3px}}
#iw-animated-cursor.iw-over-link:before{{border-color:#8fffe0;box-shadow:0 0 18px rgba(100,255,213,.85),inset 0 0 12px rgba(100,255,213,.3)}}
@keyframes cursorOrbit{{to{{transform:rotate(360deg)}}}}
.iw-spark{{width:15px!important;height:15px!important;font-size:15px!important;animation:iwSpark .85s cubic-bezier(.16,.75,.3,1) forwards!important}}
@keyframes iwSpark{{0%{{opacity:0;transform:translate(-50%,-50%) scale(.25) rotate(0deg)}}18%{{opacity:1}}100%{{opacity:0;transform:translate(-50%,-50%) scale(1.8) rotate(110deg)}}}}
@media(prefers-reduced-motion:reduce){{nav .nav-admin-premium,#iw-animated-cursor,#iw-animated-cursor:before,#iw-animated-cursor:after,.iw-spark{{animation:none!important}}}}

/* IronWolf motion effects: subtle ambient glow, card lift and cursor sparks */
@keyframes iwAmbient{{0%,100%{{opacity:.35;transform:scale(1)}}50%{{opacity:.75;transform:scale(1.08)}}}}
@keyframes iwSpark{{0%{{opacity:0;transform:translate(-50%,-50%) scale(.35) rotate(0deg)}}18%{{opacity:1}}100%{{opacity:0;transform:translate(-50%,-115%) scale(0) rotate(100deg)}}}}
body::before{{content:"";position:fixed;z-index:0;inset:-25%;pointer-events:none;background:radial-gradient(circle at 25% 35%,rgba(90,130,255,.075),transparent 25%),radial-gradient(circle at 75% 60%,rgba(50,220,190,.045),transparent 23%);animation:iwAmbient 9s ease-in-out infinite}}
nav,main{{position:relative;z-index:1}}
.card,.iw-module-card,.iw-popular-card,.dashboard-metric{{transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease}}
.card:hover{{transform:translateY(-3px);border-color:rgba(139,157,255,.38);box-shadow:0 16px 38px rgba(0,0,0,.25),0 0 24px rgba(129,140,248,.06)}}
.iw-spark{{position:fixed;z-index:99999;left:0;top:0;width:13px;height:13px;pointer-events:none;color:#aebaff;font-size:13px;line-height:1;text-shadow:0 0 12px currentColor;animation:iwSpark .65s ease-out forwards}}
.cursor-controls{{display:flex;align-items:center;gap:10px;flex:0 0 auto;padding:5px 9px;border:1px solid var(--border);border-radius:11px;background:rgba(255,255,255,.025)}}
.cursor-picker-label select{{border-color:rgba(139,157,255,.35);box-shadow:0 0 14px rgba(129,140,248,.08)}}
.cursor-picker-label select:hover{{border-color:rgba(139,157,255,.75);box-shadow:0 0 18px rgba(129,140,248,.2)}}
.cursor-size-label{{display:flex;align-items:center;gap:7px;margin:0;color:var(--muted);font-size:12px;font-weight:850;white-space:nowrap}}
.cursor-size-label input{{width:100px;accent-color:#9da7ff;cursor:ew-resize}}
.cursor-size-label output{{min-width:42px;color:#c7ceff;font-variant-numeric:tabular-nums}}
@media(prefers-reduced-motion:reduce){{body::before{{animation:none}}.iw-spark{{display:none}}.card,.iw-module-card,.iw-popular-card,.dashboard-metric{{transition:none}}}}


/* Clear, grouped top navigation */
nav:not(.module-nav){{display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));align-items:stretch;gap:8px 10px;padding:14px clamp(16px,3vw,38px);}}
nav:not(.module-nav) .brand-mark{{grid-column:1/-1;display:flex;align-items:center;min-height:42px;padding:4px 0 10px!important;margin:0!important;border:0!important;border-bottom:1px solid rgba(154,177,211,.14)!important;font-size:18px!important;}}
nav:not(.module-nav) .cursor-picker-label{{grid-column:1/-1;justify-self:start;padding:5px 10px;border:1px solid var(--border);border-radius:10px;background:rgba(255,255,255,.025);}}
nav:not(.module-nav) a:not(.brand-mark){{display:flex;align-items:center;justify-content:flex-start;min-height:39px;padding:8px 11px!important;border:1px solid rgba(154,177,211,.13)!important;border-radius:10px;background:linear-gradient(145deg,rgba(255,255,255,.045),rgba(255,255,255,.012))!important;font-size:12px!important;line-height:1.3;white-space:normal;}}
nav:not(.module-nav) a:not(.brand-mark):hover{{transform:translateY(-2px);border-color:rgba(114,199,255,.55)!important;background:rgba(114,199,255,.08)!important;box-shadow:0 8px 22px rgba(0,0,0,.18);}}
nav:not(.module-nav) a.nav-server{{background:linear-gradient(120deg,rgba(91,141,255,.16),rgba(114,199,255,.07))!important;border-color:rgba(125,161,231,.28)!important;}}
nav:not(.module-nav) a.nav-download{{background:linear-gradient(120deg,rgba(129,140,248,.18),rgba(100,239,208,.07))!important;border-color:rgba(129,140,248,.3)!important;}}
nav:not(.module-nav) .nav-logout{{display:flex;align-items:stretch;margin:0;}}
nav:not(.module-nav) .nav-logout-button{{width:100%;min-height:39px;padding:8px 11px;border:1px solid rgba(255,130,130,.18);border-radius:10px;background:rgba(255,100,100,.045);text-align:left;}}
@media(min-width:900px){{nav:not(.module-nav){{grid-template-columns:repeat(5,minmax(0,1fr));padding:14px 24px;}}}}
@media(max-width:899px){{nav:not(.module-nav){{grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;padding:12px;}}nav:not(.module-nav) .brand-mark,nav:not(.module-nav) .cursor-picker-label{{grid-column:1/-1;}}nav:not(.module-nav) a:not(.brand-mark){{min-width:0;font-size:11px!important;}}}}
@media(max-width:420px){{nav:not(.module-nav){{grid-template-columns:1fr;}}nav:not(.module-nav) .brand-mark,nav:not(.module-nav) .cursor-picker-label{{grid-column:1;}}}}

/* IronWolf dashboard design refresh */
.iw-hero{{position:relative;overflow:hidden;border-radius:24px;border:1px solid rgba(139,157,255,.3);background:radial-gradient(ellipse at 90% 0%,rgba(91,141,255,.24),transparent 42%),linear-gradient(130deg,#111b32 0%,#171a31 58%,#21182d 100%);box-shadow:0 22px 60px rgba(0,0,0,.24)}}
.iw-hero:after{{content:"";position:absolute;right:-65px;bottom:-110px;width:240px;height:240px;border:1px solid rgba(160,180,255,.12);border-radius:50%;box-shadow:0 0 0 24px rgba(160,180,255,.025),0 0 0 48px rgba(160,180,255,.02);pointer-events:none}}
main{{max-width:1320px}}
.card{{border:1px solid rgba(139,157,255,.13);background:linear-gradient(145deg,rgba(20,29,48,.96),rgba(13,20,35,.96));box-shadow:0 12px 34px rgba(0,0,0,.16)}}
.card:hover{{border-color:rgba(139,157,255,.35);box-shadow:0 18px 42px rgba(0,0,0,.24),0 0 24px rgba(129,140,248,.07)}}
.notice{{background:linear-gradient(110deg,rgba(129,140,248,.09),rgba(100,239,208,.035));border:1px solid rgba(139,157,255,.16)}}
button,.button{{font-weight:850;letter-spacing:.01em;transition:transform .16s ease,filter .16s ease,box-shadow .16s ease}}
button:not(:disabled):hover,.button:hover{{transform:translateY(-1px);filter:brightness(1.08);box-shadow:0 8px 20px rgba(99,102,241,.18)}}
table{{border:1px solid var(--border);border-radius:12px;overflow:hidden}}
tbody tr:nth-child(even){{background:rgba(255,255,255,.018)}}
td,th{{padding:13px 12px}}
@media(prefers-reduced-motion:reduce){{.card,button,.button{{transition:none}}.card:hover,button:hover,.button:hover{{transform:none}}}}
/* IronWolf visual system: consistent navigation, panels, forms and responsive layout */
:root{{--bg:#090a10;--panel:#12141d;--panel2:#1a1d28;--text:#f4f5f8;--muted:#a0a5b2;--accent:#e04455;--accent2:#ff8793;--border:rgba(224,68,85,.2);--shadow:0 20px 55px rgba(0,0,0,.42);--glow:rgba(224,68,85,.12);}}
body{{background:radial-gradient(ellipse at 8% 0%,rgba(224,68,85,.16),transparent 34%),radial-gradient(ellipse at 92% 8%,rgba(132,35,53,.12),transparent 30%),linear-gradient(180deg,#0c0b12 0%,var(--bg) 58%,#07070b 100%)}}
.top-nav{{border-bottom-color:rgba(224,68,85,.22)}}
.top-nav .brand-mark{{font-weight:1000;letter-spacing:1.8px;color:#fff!important;text-shadow:0 0 24px rgba(224,68,85,.28)}}
.module-nav{{background:linear-gradient(180deg,rgba(18,16,24,.99),rgba(10,10,16,.99))!important;border-right-color:rgba(224,68,85,.2)!important}}
.module-nav-group-title{{color:var(--accent2)!important}}
.module-nav-link{{border-radius:10px!important;transition:background .16s,border-color .16s,transform .16s}}
.module-nav-link:hover,.module-nav-link.active{{background:rgba(224,68,85,.11)!important;border-color:rgba(224,68,85,.25)!important;color:#fff!important}}
.card,.dashboard-metric,.command-group{{background:linear-gradient(145deg,rgba(22,22,31,.97),rgba(13,13,20,.98));border-color:rgba(224,68,85,.17);box-shadow:0 16px 42px rgba(0,0,0,.32)}}
.card::before{{background:linear-gradient(90deg,var(--accent),rgba(224,68,85,.3),transparent)}}
.pill{{background:rgba(224,68,85,.1);border-color:rgba(224,68,85,.28);color:#ffb3bc}}
button,.button{{background:linear-gradient(120deg,#ef5969,#a9253a)!important;color:#fff!important;border:1px solid rgba(255,150,160,.24);box-shadow:0 8px 24px rgba(160,34,55,.2)}}
button.secondary,.button.secondary{{background:rgba(43,42,53,.92)!important;color:#f4f5f8!important;border-color:rgba(255,255,255,.1)}}
button.danger,.button.danger{{background:linear-gradient(120deg,#a91f35,#72172a)!important;color:#fff!important}}
input[type=text],input[type=password],input[type=search],select,textarea{{background:rgba(8,9,14,.9);border-color:rgba(224,68,85,.2)}}
input:focus,select:focus,textarea:focus{{border-color:rgba(255,104,120,.72);box-shadow:0 0 0 4px rgba(224,68,85,.1)}}
.section-nav{{background:rgba(17,15,23,.86);border-color:rgba(224,68,85,.18)}}
.section-nav a:hover{{background:rgba(224,68,85,.1);border-color:rgba(224,68,85,.25)}}
.notice{{background:linear-gradient(110deg,rgba(224,68,85,.1),rgba(105,34,48,.08));border-color:rgba(224,68,85,.22)}}
.dashboard-card:hover{{border-color:rgba(255,110,126,.5)!important}}
@media(max-width:899px){{.module-nav{{border-color:rgba(224,68,85,.2)!important}}}}
\n{custom_theme_css}
/* IRONWOLF FUTURE BLUE — fixed blue identity with a clean sci-fi interface */
:root{{--bg:#050b18!important;--panel:#0b1730!important;--panel2:#102344!important;--text:#eaf5ff!important;--muted:#8faacb!important;--accent:#39a9ff!important;--accent2:#8bd5ff!important;--border:rgba(65,164,255,.22)!important;--glow:rgba(28,137,255,.2)!important;--shadow:0 20px 60px rgba(0,8,24,.48)!important;}}
body{{background:radial-gradient(ellipse at 12% -5%,rgba(0,132,255,.24),transparent 36%),radial-gradient(ellipse at 92% 10%,rgba(30,95,255,.17),transparent 30%),linear-gradient(180deg,#07152c 0%,#050b18 55%,#030711 100%)!important;}}
body::before{{background:radial-gradient(circle at 18% 25%,rgba(0,153,255,.10),transparent 27%),radial-gradient(circle at 82% 68%,rgba(48,102,255,.09),transparent 24%)!important;}}
nav{{background:rgba(4,12,27,.88)!important;border-bottom:1px solid rgba(64,167,255,.28)!important;box-shadow:0 8px 35px rgba(0,0,0,.28),0 1px 22px rgba(0,132,255,.08)!important;}}
nav a:first-child{{text-shadow:0 0 22px rgba(45,164,255,.5)!important;}}
nav a:first-child::first-letter{{color:#39a9ff!important;}}
nav a:not(:first-child):hover{{border-color:rgba(68,178,255,.8)!important;box-shadow:0 0 22px rgba(0,145,255,.2)!important;color:#8bd5ff!important;}}
nav a.nav-server{{background:linear-gradient(120deg,rgba(0,132,255,.24),rgba(39,102,255,.12))!important;border-color:rgba(65,164,255,.42)!important;color:#eaf5ff!important;}}
a{{color:#69c4ff!important;}}
.card,.iw-category,.dashboard-metric{{background:linear-gradient(145deg,rgba(12,29,55,.94),rgba(6,16,34,.97))!important;border-color:rgba(65,164,255,.2)!important;box-shadow:0 18px 48px rgba(0,5,20,.35),inset 0 1px 0 rgba(140,210,255,.045)!important;}}
.card::before{{background:linear-gradient(90deg,#168cff,#48c7ff 42%,transparent)!important;opacity:1!important;}}
.card::after{{background:rgba(0,125,255,.14)!important;}}
.card:hover,.dashboard-card:hover{{border-color:rgba(65,177,255,.55)!important;box-shadow:0 18px 46px rgba(0,8,25,.42),0 0 26px rgba(0,132,255,.12)!important;}}
button:not(.secondary):not(.nav-logout-button),.button:not(.secondary){{background:linear-gradient(115deg,#0878e8,#16a8ff)!important;color:#fff!important;border:1px solid rgba(111,203,255,.35)!important;box-shadow:0 7px 22px rgba(0,119,255,.2)!important;}}
button.secondary,.button.secondary{{background:linear-gradient(115deg,#102b50,#153c68)!important;color:#d9efff!important;border:1px solid rgba(65,164,255,.28)!important;}}
button.danger,.button.danger{{background:linear-gradient(115deg,#8d2945,#63233f)!important;color:#fff!important;}}
input[type=text],input[type=password],input[type=search],input[type=number],input[type=email],select,textarea{{background:rgba(4,14,31,.92)!important;border-color:rgba(65,164,255,.25)!important;color:#eaf5ff!important;}}
input:focus,select:focus,textarea:focus{{border-color:#36aaff!important;box-shadow:0 0 0 3px rgba(25,145,255,.16),0 0 18px rgba(25,145,255,.12)!important;}}
.pill,.module-nav-link.is-active{{background:rgba(0,132,255,.15)!important;border-color:rgba(65,164,255,.38)!important;color:#9cddff!important;}}
.iw-hero{{background:radial-gradient(ellipse at 85% 20%,rgba(0,145,255,.25),transparent 38%),linear-gradient(125deg,#0b2344,#0b1b36 60%,#101a39)!important;border-color:rgba(65,164,255,.32)!important;}}
.iw-hero small,.iw-kicker,.iw-heading>a{{color:#8bd5ff!important;}}
.iw-module-card,.iw-popular-card{{background:linear-gradient(135deg,rgba(7,28,55,.88),rgba(7,17,37,.92))!important;border-color:rgba(65,164,255,.22)!important;}}
.iw-popular-card{{background:linear-gradient(135deg,rgba(0,132,255,.16),rgba(8,22,45,.9))!important;}}
.iw-module-card:hover,.iw-popular-card:hover{{border-color:rgba(70,184,255,.65)!important;background:rgba(0,132,255,.13)!important;}}
.iw-icon{{background:rgba(0,132,255,.17)!important;box-shadow:inset 0 0 18px rgba(0,132,255,.08),0 0 18px rgba(0,132,255,.08)!important;}}
.module-nav,.section-nav{{background:rgba(5,18,38,.9)!important;border-color:rgba(65,164,255,.22)!important;}}
.module-nav-link:hover,.section-nav a:hover{{background:rgba(0,132,255,.12)!important;border-color:rgba(65,164,255,.3)!important;}}
.notice{{background:linear-gradient(110deg,rgba(0,132,255,.13),rgba(30,75,150,.08))!important;border-color:rgba(65,164,255,.28)!important;}}
#iw-animated-cursor{{filter:drop-shadow(0 0 12px rgba(45,170,255,.85))!important;}}
#iw-animated-cursor:before{{border-color:rgba(80,195,255,.9)!important;box-shadow:0 0 14px rgba(30,160,255,.7),inset 0 0 10px rgba(30,160,255,.25)!important;}}
#iw-animated-cursor:after{{border-color:rgba(92,143,255,.75)!important;}}
.iw-spark{{color:#7bd4ff!important;text-shadow:0 0 14px #168cff!important;}}
@media(prefers-reduced-motion:no-preference){{.card,.iw-module-card,.iw-popular-card,button,.button{{transition:transform .2s ease,border-color .2s ease,box-shadow .2s ease,background .2s ease!important;}}button:hover,.button:hover{{transform:translateY(-2px)!important;}}}}
@media(max-width:760px){{main{{margin-top:24px!important;}}.card{{padding:19px!important;border-radius:16px!important;}}}}
/* Restore the original grouped navigation layout. */

/* IronWolf dashboard: consistent left rail, calmer content hierarchy */
:root{{--accent:#39a9ff!important;--accent2:#8bd5ff!important;--border:rgba(65,164,255,.22)!important;}}
.module-nav{{position:fixed!important;z-index:20!important;top:64px!important;left:0!important;bottom:0!important;width:246px!important;height:auto!important;max-height:none!important;overflow-y:auto!important;overflow-x:hidden!important;display:flex!important;flex-direction:column!important;align-items:stretch!important;flex-wrap:nowrap!important;gap:5px!important;margin:0!important;padding:18px 12px 28px!important;border:0!important;border-right:1px solid rgba(65,164,255,.22)!important;border-radius:0!important;background:rgba(5,15,32,.98)!important;box-shadow:12px 0 35px rgba(0,0,0,.18)!important;}}
.module-nav-title{{padding:8px 10px 12px!important;color:#8bd5ff!important;font-size:11px!important;font-weight:950!important;letter-spacing:1.5px!important;}}
.module-search-label{{margin:0 7px 5px!important;color:#8faacb!important;font-size:11px!important;}}
.module-nav-search{{width:100%!important;margin:0 0 10px!important;padding:10px 12px!important;border-radius:10px!important;}}
.module-nav-list{{display:flex!important;flex-direction:column!important;gap:4px!important;width:100%!important;}}
.module-nav-group-title{{padding:13px 9px 5px!important;margin-top:8px!important;border-top:1px solid rgba(65,164,255,.16)!important;color:#63bfff!important;font-size:10px!important;letter-spacing:1.1px!important;}}
.module-nav-link{{display:flex!important;align-items:center!important;width:100%!important;min-height:38px!important;padding:8px 10px!important;border:1px solid transparent!important;border-radius:9px!important;color:#a9bdd6!important;font-size:12px!important;white-space:normal!important;}}
.module-nav-link:hover{{background:rgba(0,132,255,.12)!important;border-color:rgba(65,164,255,.25)!important;color:#eaf5ff!important;}}
.module-nav-link.is-active{{background:linear-gradient(100deg,rgba(0,132,255,.23),rgba(0,132,255,.07))!important;border-color:rgba(65,164,255,.4)!important;color:#9cddff!important;box-shadow:inset 3px 0 #39a9ff,0 0 16px rgba(0,132,255,.08)!important;}}
@media(min-width:900px){{body{{padding-left:246px!important;}}main{{max-width:1500px!important;margin:28px auto!important;padding:0 32px 50px!important;}}}}
@media(max-width:899px){{body{{padding-left:210px!important;}}.module-nav{{top:58px!important;width:210px!important;padding:13px 9px 22px!important;}}main{{margin:22px auto!important;padding:0 15px 40px!important;}}.module-nav-link{{min-height:35px!important;font-size:11px!important;}}.module-nav-group-title{{font-size:9px!important;}}}}
@media(max-width:560px){{body{{padding-left:184px!important;}}.module-nav{{width:184px!important;top:56px!important;padding:10px 7px 18px!important;}}main{{padding-left:10px!important;padding-right:10px!important;}}.card{{padding:15px!important;}}.iw-metrics{{grid-template-columns:1fr 1fr!important;}}}}
/* Simplify module cards and forms: consistent spacing, readable labels, no visual clutter */
.iw-category{{padding:17px!important;margin:0 0 16px!important;border-radius:14px!important;}}
.iw-card-grid{{grid-template-columns:repeat(auto-fit,minmax(min(100%,245px),1fr))!important;gap:9px!important;}}
.iw-module-card,.iw-popular-card{{min-height:108px!important;padding:17px 16px!important;border-radius:11px!important;}}
.card{{margin:14px 0!important;border-radius:15px!important;}}
form label{{display:block!important;margin:14px 0 6px!important;font-size:12px!important;font-weight:800!important;color:#c6dcf4!important;}}
form input:not([type=checkbox]):not([type=radio]):not([type=hidden]),form select,form textarea{{width:100%!important;max-width:100%!important;min-height:42px!important;padding:10px 12px!important;border-radius:10px!important;}}
form .check{{display:flex!important;align-items:center!important;gap:10px!important;padding:10px 12px!important;margin:8px 0!important;border:1px solid rgba(65,164,255,.15)!important;border-radius:10px!important;background:rgba(0,95,180,.06)!important;}}
form .check label{{margin:0!important;}}
.notice{{border-radius:11px!important;}}

/* IRONWOLF // NEXUS INTERFACE — visual system refresh */
:root{{--bg:#060a12;--panel:#0d1523;--panel2:#111e30;--text:#eaf4ff;--muted:#91a7bf;--accent:#62e7ff;--accent2:#a8f4ff;--border:rgba(116,190,224,.17);--shadow:0 24px 70px rgba(0,0,0,.42);--glow:rgba(37,205,255,.14);}}
html{{scroll-padding-top:92px;background:#060a12}}
body{{position:relative;padding:76px 0 0 282px!important;background:radial-gradient(ellipse at 72% 0%,rgba(0,177,255,.13),transparent 35%),radial-gradient(ellipse at 92% 54%,rgba(97,65,255,.09),transparent 32%),linear-gradient(145deg,#060a12 0%,#09111d 54%,#070b14 100%)!important;color:#eaf4ff!important;font-family:Inter,"Segoe UI",ui-sans-serif,system-ui,sans-serif!important;}}
body::before{{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;background-image:linear-gradient(rgba(88,180,220,.035) 1px,transparent 1px),linear-gradient(90deg,rgba(88,180,220,.035) 1px,transparent 1px);background-size:44px 44px;mask-image:linear-gradient(to bottom,rgba(0,0,0,.7),transparent 85%);}}
.top-nav{{position:fixed!important;inset:0 0 auto 0!important;height:76px!important;width:100%!important;padding:0 30px!important;display:flex!important;gap:12px!important;align-items:center!important;z-index:30!important;border:0!important;border-bottom:1px solid rgba(90,205,240,.19)!important;border-radius:0!important;background:rgba(5,10,19,.88)!important;backdrop-filter:blur(24px) saturate(150%)!important;box-shadow:0 12px 42px rgba(0,0,0,.32)!important;}}
.top-nav::after{{content:"SYSTEM ONLINE";display:inline-flex;align-items:center;gap:8px;margin-left:8px;padding:6px 10px;border:1px solid rgba(68,235,180,.2);border-radius:99px;color:#7ef3c2;font-size:9px;font-weight:900;letter-spacing:1.3px;white-space:nowrap;}}
.top-nav::before{{content:"";position:absolute;left:0;bottom:-1px;width:30%;height:1px;background:linear-gradient(90deg,transparent,#56e5ff,transparent);opacity:.8;}}
.top-nav .brand-mark{{margin-right:auto!important;font-size:17px!important;letter-spacing:2px!important;color:#f3fbff!important;text-shadow:0 0 24px rgba(73,218,255,.28)!important;}}
.top-nav .brand-mark::first-letter{{color:#61eaff!important;}}
.top-nav .brand-mark .muted{{color:#6e91ad!important;font-size:10px!important;letter-spacing:1.6px!important;}}
.top-nav a.nav-server,.top-nav a:not(.brand-mark){{padding:9px 13px!important;border:1px solid rgba(109,192,222,.16)!important;border-radius:10px!important;background:rgba(13,28,43,.74)!important;color:#a9c9dc!important;font-size:11px!important;font-weight:800!important;transition:all .2s ease!important;}}
.top-nav a.nav-server:hover,.top-nav a:not(.brand-mark):hover{{transform:translateY(-1px)!important;border-color:rgba(83,224,255,.5)!important;background:rgba(27,67,86,.5)!important;color:#e8fbff!important;box-shadow:0 0 22px rgba(58,210,255,.12)!important;}}
.top-nav .nav-logout-button{{padding:9px 13px!important;border-radius:10px!important;border:1px solid rgba(255,105,125,.24)!important;background:rgba(94,26,43,.22)!important;color:#ff9eae!important;font-size:11px!important;}}
.cursor-controls{{gap:8px!important;margin-left:0!important;padding:5px 8px!important;border:1px solid rgba(109,192,222,.13)!important;border-radius:10px!important;background:rgba(10,23,37,.7)!important;}}
.cursor-controls label{{margin:0!important;font-size:9px!important;color:#7899b3!important;}}
.cursor-controls select{{min-height:28px!important;width:auto!important;padding:3px 22px 3px 7px!important;font-size:10px!important;}}
.cursor-controls input{{width:65px!important;}}
.module-nav{{position:fixed!important;z-index:20!important;top:76px!important;bottom:0!important;left:0!important;width:262px!important;height:auto!important;max-height:none!important;overflow-y:auto!important;overflow-x:hidden!important;display:flex!important;flex-direction:column!important;align-items:stretch!important;gap:5px!important;margin:0!important;padding:22px 14px 28px!important;border:0!important;border-right:1px solid rgba(91,187,222,.17)!important;border-radius:0!important;background:linear-gradient(180deg,rgba(8,19,31,.98),rgba(6,13,23,.98))!important;box-shadow:12px 0 42px rgba(0,0,0,.22)!important;scrollbar-width:thin!important;scrollbar-color:#24506a transparent!important;}}
.module-nav-title{{padding:8px 10px 15px!important;color:#65e5ff!important;font-size:10px!important;font-weight:950!important;letter-spacing:2px!important;}}
.module-nav-title::before{{content:"◈";margin-right:8px;color:#8df7ff;font-size:14px;}}
.module-search-label{{margin:0 7px 6px!important;color:#6888a2!important;font-size:9px!important;font-weight:850!important;letter-spacing:1.2px!important;text-transform:uppercase!important;}}
.module-nav-search{{margin:0 0 14px!important;padding:11px 13px!important;border:1px solid rgba(88,187,222,.19)!important;border-radius:10px!important;background:rgba(3,10,19,.78)!important;color:#e9f8ff!important;font-size:12px!important;}}
.module-nav-search:focus{{border-color:rgba(73,222,255,.65)!important;box-shadow:0 0 0 3px rgba(73,222,255,.09)!important;}}
.module-nav-list{{gap:3px!important;}}
.module-nav-group-title{{margin-top:13px!important;padding:12px 9px 6px!important;border-top:1px solid rgba(81,178,210,.12)!important;color:#5e9bb5!important;font-size:9px!important;font-weight:950!important;letter-spacing:1.5px!important;}}
.module-nav-link{{position:relative!important;min-height:36px!important;padding:8px 11px!important;border:1px solid transparent!important;border-radius:8px!important;color:#8fa9bd!important;font-size:11px!important;font-weight:650!important;transition:all .16s ease!important;}}
.module-nav-link:hover{{transform:translateX(2px)!important;border-color:rgba(81,211,245,.18)!important;background:rgba(22,83,107,.2)!important;color:#e4faff!important;}}
.module-nav-link.is-active{{border-color:rgba(76,221,255,.28)!important;background:linear-gradient(90deg,rgba(35,175,213,.19),rgba(22,88,121,.06))!important;color:#9bf0ff!important;box-shadow:inset 2px 0 #54e8ff,0 0 20px rgba(43,198,236,.07)!important;}}
main{{position:relative!important;max-width:1600px!important;width:100%!important;margin:0 auto!important;padding:34px clamp(18px,3vw,48px) 70px!important;}}
main>p:last-child{{margin-top:52px!important;border-top:1px solid rgba(101,184,218,.13)!important;color:#5f7f99!important;font-size:10px!important;letter-spacing:1.1px!important;}}
h1,h2,h3{{color:#edf8ff!important;}}
h1{{font-size:clamp(29px,3.6vw,44px)!important;letter-spacing:-1.4px!important;}}
h2{{font-size:20px!important;letter-spacing:-.4px!important;}}
h3{{color:#70dff5!important;font-size:10px!important;letter-spacing:1.7px!important;}}
a{{color:#70e5ff!important;}}
.iw-hero{{position:relative!important;isolation:isolate!important;overflow:hidden!important;min-height:218px!important;margin:0 0 18px!important;padding:36px clamp(22px,4vw,48px)!important;border:1px solid rgba(78,210,246,.23)!important;border-radius:22px!important;background:radial-gradient(ellipse at 88% 28%,rgba(42,207,255,.18),transparent 33%),radial-gradient(ellipse at 72% 110%,rgba(109,81,255,.15),transparent 42%),linear-gradient(115deg,rgba(12,31,48,.98),rgba(9,20,36,.97) 58%,rgba(15,18,42,.98))!important;box-shadow:0 24px 65px rgba(0,0,0,.27),inset 0 1px rgba(255,255,255,.035)!important;}}
.iw-hero::after{{content:"IW";position:absolute;z-index:-1;right:4%;top:50%;transform:translateY(-50%);font-size:clamp(100px,17vw,220px);font-weight:1000;letter-spacing:-.12em;line-height:1;color:rgba(103,224,255,.045);text-shadow:0 0 60px rgba(49,198,245,.07);pointer-events:none;}}
.iw-hero .iw-kicker{{display:inline-flex;align-items:center;gap:9px;color:#67e8ff!important;font-size:9px!important;letter-spacing:2.4px!important;}}
.iw-hero .iw-kicker::before{{content:"";width:22px;height:1px;background:#60e7ff;box-shadow:0 0 12px #60e7ff;}}
.iw-hero h1{{margin:14px 0 8px!important;font-size:clamp(30px,4vw,46px)!important;}}
.iw-hero p{{max-width:680px!important;color:#a9c4d7!important;font-size:13px!important;}}
.iw-hero small{{color:#5d829d!important;font-size:9px!important;letter-spacing:1.8px!important;}}
.iw-metrics{{grid-template-columns:repeat(4,minmax(0,1fr))!important;gap:12px!important;margin:0 0 30px!important;}}
.iw-metrics>div{{position:relative!important;overflow:hidden!important;padding:17px 19px!important;border:1px solid rgba(104,190,222,.17)!important;border-radius:14px!important;background:linear-gradient(145deg,rgba(15,34,51,.86),rgba(8,19,32,.88))!important;box-shadow:inset 0 1px rgba(255,255,255,.025)!important;}}
.iw-metrics>div::after{{content:"";position:absolute;right:-24px;bottom:-42px;width:90px;height:90px;border:1px solid rgba(82,219,248,.11);border-radius:50%;box-shadow:0 0 0 10px rgba(82,219,248,.025),0 0 0 22px rgba(82,219,248,.018);}}
.iw-metrics small{{color:#7899b1!important;font-size:9px!important;font-weight:850!important;letter-spacing:1.2px!important;text-transform:uppercase!important;}}
.iw-metrics strong{{color:#a9f3ff!important;font-size:29px!important;font-weight:850!important;text-shadow:0 0 24px rgba(79,221,255,.12)!important;}}
.iw-section{{margin:0 0 32px!important;}}
.iw-heading{{margin:0 0 15px!important;}}
.iw-heading h2{{margin:5px 0!important;font-size:22px!important;}}
.iw-heading p{{color:#7797ad!important;font-size:11px!important;}}
.iw-heading .iw-kicker{{color:#5fcfe9!important;font-size:9px!important;letter-spacing:1.8px!important;}}
.iw-card-grid{{grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr))!important;gap:12px!important;}}
.iw-module-card,.iw-popular-card{{min-height:120px!important;padding:19px!important;border:1px solid rgba(104,190,222,.15)!important;border-radius:13px!important;background:linear-gradient(140deg,rgba(15,34,52,.8),rgba(8,19,32,.86))!important;}}
.iw-module-card:hover,.iw-popular-card:hover{{transform:translateY(-3px)!important;border-color:rgba(82,222,255,.4)!important;background:linear-gradient(140deg,rgba(17,55,72,.8),rgba(10,25,42,.9))!important;box-shadow:0 15px 35px rgba(0,0,0,.22),0 0 24px rgba(55,201,234,.06)!important;}}
.iw-icon{{border:1px solid rgba(82,218,245,.14)!important;background:rgba(38,177,211,.1)!important;color:#79eaff!important;}}
.iw-module-card strong,.iw-popular-card strong{{color:#e5f7ff!important;font-size:15px!important;}}
.iw-module-card small,.iw-popular-card small{{color:#7796ac!important;font-size:12px!important;}}
.iw-arrow{{color:#65eaff!important;}}
.iw-category{{padding:22px!important;margin:0 0 18px!important;border:1px solid rgba(104,190,222,.15)!important;border-radius:16px!important;background:linear-gradient(145deg,rgba(12,28,44,.78),rgba(8,18,30,.72))!important;}}
.iw-category>h2{{color:#dff8ff!important;}}
.card{{border:1px solid rgba(106,187,218,.16)!important;border-radius:16px!important;background:linear-gradient(145deg,rgba(14,29,46,.95),rgba(8,18,31,.96))!important;box-shadow:0 18px 48px rgba(0,0,0,.2)!important;backdrop-filter:blur(16px)!important;}}
.card::before{{height:1px!important;background:linear-gradient(90deg,#5be7ff,rgba(100,116,255,.35),transparent)!important;}}
.card::after{{background:rgba(41,185,224,.08)!important;}}
.card p,.card li{{color:#91a9bd!important;}}
.dashboard-metric{{border:1px solid rgba(106,187,218,.16)!important;border-radius:13px!important;background:rgba(7,18,30,.72)!important;}}
.dashboard-metric strong{{color:#a3efff!important;}}
.dashboard-metric span{{color:#7896ac!important;}}
button,.button{{border:1px solid rgba(84,220,250,.24)!important;border-radius:10px!important;background:linear-gradient(110deg,#147b9d,#17628b)!important;color:#f2fcff!important;font-weight:850!important;box-shadow:0 6px 18px rgba(0,143,190,.12)!important;transition:transform .18s,filter .18s,box-shadow .18s!important;}}
button:hover,.button:hover{{transform:translateY(-1px)!important;filter:brightness(1.13)!important;box-shadow:0 9px 24px rgba(0,170,220,.2)!important;}}
button.secondary,.button.secondary{{background:rgba(20,43,62,.8)!important;border-color:rgba(105,173,207,.2)!important;color:#b9d7e8!important;}}
button.danger,.button.danger{{background:linear-gradient(110deg,#8e2b47,#68233d)!important;border-color:rgba(255,110,142,.25)!important;}}
input[type=text],input[type=password],input[type=search],select,textarea,form input:not([type=checkbox]):not([type=radio]):not([type=hidden]){{border:1px solid rgba(100,185,219,.19)!important;border-radius:10px!important;background:rgba(4,12,22,.85)!important;color:#eaf8ff!important;}}
input:focus,select:focus,textarea:focus{{border-color:rgba(84,223,255,.58)!important;box-shadow:0 0 0 3px rgba(61,205,241,.09)!important;}}
label{{color:#a9c3d5!important;}}
.notice{{border:1px solid rgba(88,207,237,.19)!important;border-radius:13px!important;background:linear-gradient(110deg,rgba(24,116,143,.12),rgba(68,73,150,.08))!important;color:#b9d7e7!important;}}
.pill{{border-color:rgba(81,222,255,.25)!important;background:rgba(34,178,212,.1)!important;color:#8cecff!important;}}
table{{width:100%!important;border-collapse:collapse!important;border:1px solid rgba(100,185,219,.14)!important;border-radius:12px!important;overflow:hidden!important;background:rgba(5,15,26,.45)!important;}}
th{{background:rgba(27,82,105,.28)!important;color:#8de9fa!important;font-size:10px!important;letter-spacing:1px!important;text-transform:uppercase!important;}}
td,th{{padding:11px 13px!important;border-bottom:1px solid rgba(100,185,219,.1)!important;text-align:left!important;}}
tr:hover td{{background:rgba(37,154,190,.045)!important;}}
code{{border-color:rgba(100,185,219,.17)!important;background:#07111d!important;color:#8feaff!important;}}
:focus-visible{{outline:2px solid #64e7ff!important;outline-offset:3px!important;}}
@media(max-width:1100px){{.top-nav{{padding:0 18px!important;}}.top-nav::after{{display:none!important;}}.cursor-controls{{display:none!important;}}.iw-metrics{{grid-template-columns:repeat(2,minmax(0,1fr))!important;}}}}
@media(max-width:899px){{body{{padding:70px 0 0!important;}}.top-nav{{height:70px!important;padding:0 14px!important;gap:8px!important;}}.top-nav .brand-mark{{font-size:14px!important;}}.top-nav .brand-mark .muted{{display:none!important;}}.top-nav a.nav-server,.top-nav a:not(.brand-mark){{padding:7px 9px!important;font-size:10px!important;}}.module-nav{{position:relative!important;top:auto!important;left:auto!important;bottom:auto!important;width:auto!important;height:auto!important;max-height:260px!important;margin:0 12px 14px!important;padding:12px!important;border:1px solid rgba(91,187,222,.17)!important;border-radius:14px!important;}}.module-nav-list{{display:flex!important;flex-direction:row!important;flex-wrap:wrap!important;gap:4px!important;}}.module-nav-group-title{{flex:0 0 100%!important;margin-top:7px!important;}}.module-nav-link{{flex:0 0 auto!important;width:auto!important;min-height:32px!important;white-space:nowrap!important;}}main{{margin:0 auto!important;padding:18px 14px 45px!important;}}.iw-hero{{padding:27px 23px!important;}}}}
@media(max-width:560px){{.top-nav{{height:64px!important;padding:0 9px!important;}}body{{padding-top:64px!important;}}.top-nav .brand-mark{{font-size:12px!important;letter-spacing:1px!important;}}.top-nav a.nav-server,.top-nav a:not(.brand-mark){{padding:6px 7px!important;font-size:9px!important;}}.top-nav .nav-logout-button{{padding:6px 8px!important;font-size:9px!important;}}.module-nav{{max-height:220px!important;margin:0 8px 10px!important;padding:9px!important;}}main{{padding:14px 9px 38px!important;}}.iw-hero{{min-height:0!important;padding:23px 18px!important;border-radius:16px!important;}}.iw-hero::after{{right:0!important;font-size:100px!important;}}.iw-metrics{{gap:8px!important;}}.iw-metrics>div{{padding:12px!important;}}.iw-metrics strong{{font-size:23px!important;}}.card{{padding:16px!important;}}.iw-card-grid{{grid-template-columns:1fr!important;}}.iw-heading{{align-items:flex-start!important;flex-direction:column!important;}}}}
@media(prefers-reduced-motion:reduce){{*,*::before,*::after{{scroll-behavior:auto!important;animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important;}}}}

/* Refined original IronWolf visual identity */
:root{{--bg:#080d18!important;--panel:#111b2b!important;--panel2:#17243a!important;--text:#edf4ff!important;--muted:#9aabc2!important;--accent:#70c8f2!important;--accent2:#b8e7ff!important;--border:rgba(125,170,215,.2)!important;--shadow:0 18px 48px rgba(0,0,0,.28)!important;--glow:rgba(73,154,220,.09)!important;}}
body{{background-color:#080d18!important;background-image:radial-gradient(ellipse at 8% 0%,rgba(55,126,207,.17),transparent 34%),radial-gradient(ellipse at 94% 7%,rgba(63,190,204,.08),transparent 27%),linear-gradient(180deg,#0b1424 0%,#080d18 65%,#070a12 100%)!important;color:var(--text)!important;font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif!important}}
.top-nav{{background:rgba(8,14,25,.9)!important;border-bottom:1px solid rgba(125,170,215,.2)!important;box-shadow:0 8px 28px rgba(0,0,0,.22)!important;backdrop-filter:blur(18px)!important}}
.top-nav .brand-mark{{font-size:18px!important;letter-spacing:1px!important;text-shadow:0 0 18px rgba(91,177,236,.2)!important}}
.top-nav a.nav-server{{background:linear-gradient(135deg,rgba(56,112,175,.22),rgba(46,156,176,.12))!important;border-color:rgba(111,177,222,.26)!important;color:#e5f3ff!important}}
.top-nav a.nav-server:hover{{border-color:rgba(112,200,242,.6)!important;box-shadow:0 5px 18px rgba(42,130,190,.13)!important}}
main{{max-width:1280px!important;margin:36px auto!important;padding:0 24px 54px!important}}
h1{{font-size:clamp(30px,4vw,43px)!important;font-weight:850!important;letter-spacing:-.9px!important}}
h2{{font-weight:800!important;letter-spacing:-.3px!important}}
h3{{color:#8edcf5!important;letter-spacing:.7px!important}}
.card{{background:linear-gradient(145deg,rgba(19,31,50,.96),rgba(12,20,34,.98))!important;border:1px solid rgba(117,160,207,.2)!important;border-radius:17px!important;box-shadow:0 15px 42px rgba(0,0,0,.24)!important;backdrop-filter:blur(10px)!important}}
.card::before{{height:2px!important;opacity:.65!important;background:linear-gradient(90deg,var(--accent),rgba(104,150,230,.65),transparent)!important}}
.card::after{{background:rgba(73,154,220,.07)!important;filter:blur(24px)!important}}
.grid>a.card:hover{{transform:translateY(-3px)!important;border-color:rgba(112,200,242,.48)!important;box-shadow:0 22px 54px rgba(0,0,0,.34)!important}}
.dashboard-metric{{background:linear-gradient(145deg,rgba(20,34,54,.96),rgba(12,21,36,.96))!important;border:1px solid rgba(117,160,207,.2)!important;border-radius:14px!important}}
.dashboard-metric strong{{color:#b8e7ff!important}}
.dashboard-metric span{{letter-spacing:.2px!important}}
.pill{{background:rgba(74,164,211,.12)!important;border-color:rgba(112,200,242,.3)!important;color:#a9e5ff!important;letter-spacing:.8px!important}}
button,.button{{background:linear-gradient(125deg,#75c9f1,#478fd0)!important;color:#071321!important;border:1px solid rgba(169,225,255,.3)!important;border-radius:11px!important;box-shadow:0 7px 20px rgba(45,133,190,.16)!important;font-weight:800!important}}
button:hover,.button:hover{{filter:brightness(1.08)!important;box-shadow:0 10px 26px rgba(45,133,190,.22)!important}}
button.secondary,.button.secondary{{background:rgba(31,49,73,.86)!important;border-color:rgba(125,170,215,.24)!important;color:#e4f0ff!important;box-shadow:none!important}}
input[type=text],input[type=password],input[type=search],select,textarea{{background:rgba(6,12,22,.82)!important;border-color:rgba(125,170,215,.24)!important;border-radius:11px!important}}
input:focus,select:focus,textarea:focus{{border-color:rgba(112,200,242,.72)!important;box-shadow:0 0 0 4px rgba(112,200,242,.1)!important}}
.notice{{background:linear-gradient(110deg,rgba(49,113,166,.14),rgba(43,142,155,.08))!important;border-color:rgba(112,200,242,.24)!important;border-radius:12px!important}}
.section-nav{{background:rgba(11,19,32,.78)!important;border-color:rgba(125,170,215,.2)!important}}
.section-nav a:hover{{background:rgba(74,164,211,.1)!important;border-color:rgba(112,200,242,.32)!important}}
.command-group{{background:rgba(8,15,27,.56)!important;border-color:rgba(125,170,215,.18)!important}}
table{{background:rgba(7,14,25,.55)!important;border-color:rgba(125,170,215,.18)!important}}
th{{background:rgba(41,88,125,.3)!important;color:#a9e5ff!important}}
td,th{{border-bottom-color:rgba(125,170,215,.13)!important}}
tr:hover td{{background:rgba(69,151,195,.06)!important}}
code{{background:#081321!important;border-color:rgba(125,170,215,.22)!important;color:#a9e5ff!important}}
.cursor-controls{{opacity:.85!important}}
@media(max-width:899px){{main{{margin:20px auto!important;padding:16px 14px 44px!important}}}}
@media(max-width:560px){{main{{padding:13px 9px 36px!important}}.card{{padding:17px!important}}}}
/* IronWolf UI polish: clearer hierarchy, calmer glow, and consistent interactions */
:root{{--radius:16px!important;--panel-hover:#1a2b43!important;}}
html{{scroll-behavior:smooth!important;}}
.top-nav{{min-height:68px!important;padding:0 clamp(14px,3vw,34px)!important;}}
.top-nav .brand-mark{{display:inline-flex!important;align-items:center!important;gap:10px!important;font-weight:900!important;letter-spacing:1.35px!important;}}
.top-nav a{{transition:background .18s ease,border-color .18s ease,color .18s ease,transform .18s ease!important;}}
.top-nav a:not(.brand-mark):hover{{transform:translateY(-1px)!important;background:rgba(95,174,220,.1)!important;}}
.module-nav{{background:linear-gradient(180deg,rgba(13,25,42,.96),rgba(9,17,30,.96))!important;border:1px solid rgba(125,170,215,.2)!important;border-radius:16px!important;box-shadow:0 18px 42px rgba(0,0,0,.2)!important;}}
.module-nav-link{{border:1px solid transparent!important;border-radius:9px!important;transition:background .18s ease,border-color .18s ease,color .18s ease,padding .18s ease!important;}}
.module-nav-link:hover,.module-nav-link.active,.module-nav-link[aria-current="page"]{{background:linear-gradient(100deg,rgba(74,164,211,.16),rgba(74,164,211,.045))!important;border-color:rgba(112,200,242,.2)!important;color:#d9f3ff!important;}}
main{{padding-top:4px!important;}}
main>h1{{line-height:1.12!important;text-wrap:balance!important;}}
main>p.muted{{max-width:820px!important;line-height:1.7!important;}}
.card{{position:relative!important;overflow:hidden!important;transition:border-color .2s ease,box-shadow .2s ease,transform .2s ease!important;}}
.card:hover{{border-color:rgba(112,200,242,.31)!important;box-shadow:0 18px 46px rgba(0,0,0,.3)!important;}}
.card h2{{line-height:1.25!important;}}
.card p,.card li{{line-height:1.65!important;}}
.iw-hero{{position:relative!important;isolation:isolate!important;overflow:hidden!important;background:radial-gradient(ellipse at 85% 0%,rgba(89,185,232,.16),transparent 38%),linear-gradient(135deg,#142941,#0c1728 72%)!important;border:1px solid rgba(112,200,242,.28)!important;box-shadow:0 22px 58px rgba(0,0,0,.3)!important;}}
.iw-hero::before{{content:"";position:absolute;inset:0;z-index:-1;pointer-events:none;background:linear-gradient(115deg,transparent 35%,rgba(143,216,255,.045) 58%,transparent 78%);}}
.iw-hero h1{{max-width:780px!important;line-height:1.08!important;letter-spacing:-1.1px!important;}}
.iw-heading{{gap:18px!important;margin-bottom:20px!important;}}
.iw-metrics{{gap:14px!important;}}
.iw-metrics>div,.dashboard-metric{{min-width:0!important;transition:transform .18s ease,border-color .18s ease,background .18s ease!important;}}
.iw-metrics>div:hover,.dashboard-metric:hover{{transform:translateY(-2px)!important;border-color:rgba(112,200,242,.38)!important;background:linear-gradient(145deg,rgba(24,43,66,.98),rgba(12,22,37,.98))!important;}}
.iw-metrics strong,.dashboard-metric strong{{font-variant-numeric:tabular-nums!important;letter-spacing:-.7px!important;}}
.iw-card-grid{{gap:15px!important;}}
button,.button{{min-height:40px!important;padding:10px 16px!important;letter-spacing:.1px!important;transition:transform .18s ease,filter .18s ease,box-shadow .18s ease!important;}}
button:active,.button:active{{transform:translateY(0) scale(.985)!important;}}
button:focus-visible,.button:focus-visible,a:focus-visible{{outline:2px solid #8bdcff!important;outline-offset:3px!important;}}
label{{display:block!important;line-height:1.5!important;}}
label small,.muted{{line-height:1.6!important;}}
input,select,textarea{{min-height:40px!important;}}
textarea{{line-height:1.55!important;}}
hr{{border:0!important;border-top:1px solid rgba(125,170,215,.16)!important;margin:24px 0!important;}}
.notice{{box-shadow:inset 3px 0 0 rgba(112,200,242,.48)!important;}}
.pill{{display:inline-flex!important;align-items:center!important;gap:6px!important;padding:5px 10px!important;border-radius:999px!important;font-size:10px!important;font-weight:850!important;}}
table{{border-radius:13px!important;}}
tbody tr{{transition:background .15s ease!important;}}
@media(min-width:1200px){{main{{max-width:1320px!important;}}.iw-card-grid{{grid-template-columns:repeat(3,minmax(0,1fr))!important;}}}}
@media(max-width:899px){{.module-nav{{box-shadow:none!important;}}.module-nav-link{{padding:8px 11px!important;}}.iw-hero{{margin-top:4px!important;}}}}
@media(max-width:560px){{.top-nav{{gap:6px!important;}}.top-nav a{{max-width:48vw!important;}}.iw-heading{{gap:10px!important;}}.iw-metrics{{grid-template-columns:repeat(2,minmax(0,1fr))!important;}}.iw-metrics strong{{font-size:21px!important;}}.card{{border-radius:14px!important;}}button,.button{{min-height:42px!important;}}}}
@media(prefers-reduced-motion:reduce){{html{{scroll-behavior:auto!important;}}.card,.button,.module-nav-link,.dashboard-metric{{transition:none!important;}}}}

/* IRONWOLF // AURORA UI — unified futuristic design system */
:root{{--bg:#050b14!important;--panel:#0b1725!important;--panel2:#102238!important;--text:#eaf6ff!important;--muted:#91a9bc!important;--accent:#56dcff!important;--accent2:#a9efff!important;--border:rgba(105,207,239,.17)!important;--shadow:0 20px 55px rgba(0,0,0,.32)!important;}}
html{{background:#050b14!important;scroll-behavior:smooth!important;scroll-padding-top:100px!important;}}
body{{position:relative!important;min-height:100vh!important;padding:76px 0 0 274px!important;background:radial-gradient(ellipse at 70% -8%,rgba(0,194,255,.14),transparent 38%),radial-gradient(ellipse at 100% 50%,rgba(58,99,255,.08),transparent 32%),linear-gradient(145deg,#050b14,#081321 52%,#050a12)!important;color:#eaf6ff!important;font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif!important;font-size:14px!important;line-height:1.65!important;}}
body::before{{content:""!important;position:fixed!important;inset:0!important;z-index:0!important;pointer-events:none!important;background-image:linear-gradient(rgba(102,203,235,.025) 1px,transparent 1px),linear-gradient(90deg,rgba(102,203,235,.025) 1px,transparent 1px)!important;background-size:48px 48px!important;mask-image:linear-gradient(to bottom,rgba(0,0,0,.7),transparent 88%)!important;}}
.top-nav{{position:fixed!important;z-index:50!important;inset:0 0 auto!important;height:76px!important;width:100%!important;display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;align-items:center!important;gap:9px!important;overflow-x:auto!important;overflow-y:hidden!important;padding:0 25px!important;border:0!important;border-bottom:1px solid rgba(89,207,239,.18)!important;border-radius:0!important;background:rgba(4,11,20,.91)!important;backdrop-filter:blur(22px) saturate(145%)!important;box-shadow:0 10px 38px rgba(0,0,0,.26)!important;}}
.top-nav::before{{content:""!important;position:absolute!important;left:0!important;bottom:-1px!important;width:34%!important;height:1px!important;background:linear-gradient(90deg,transparent,#54e3ff,rgba(104,132,255,.65),transparent)!important;}}
.top-nav::after{{content:"● SYSTEM ONLINE"!important;display:inline-flex!important;align-items:center!important;flex:0 0 auto!important;margin-left:6px!important;padding:6px 10px!important;border:1px solid rgba(78,232,181,.2)!important;border-radius:99px!important;background:rgba(38,194,143,.07)!important;color:#78edc0!important;font-size:9px!important;font-weight:900!important;letter-spacing:1.1px!important;white-space:nowrap!important;}}
.top-nav .brand-mark{{display:inline-flex!important;align-items:center!important;flex:0 0 auto!important;margin:0 auto 0 0!important;padding:8px 10px!important;border:0!important;color:#f0fbff!important;font-size:17px!important;font-weight:1000!important;letter-spacing:2px!important;text-shadow:0 0 22px rgba(68,217,255,.28)!important;white-space:nowrap!important;}}
.top-nav .brand-mark::first-letter{{color:#56dcff!important;}}.top-nav .brand-mark .muted{{color:#7298ae!important;font-size:9px!important;letter-spacing:1.4px!important;}}
.top-nav a.nav-server,.top-nav a:not(.brand-mark){{display:inline-flex!important;align-items:center!important;justify-content:center!important;flex:0 0 auto!important;min-height:36px!important;width:auto!important;min-width:max-content!important;padding:8px 11px!important;border:1px solid rgba(104,194,224,.14)!important;border-radius:10px!important;background:rgba(14,34,51,.72)!important;color:#b6d2e1!important;font-size:11px!important;font-weight:800!important;text-decoration:none!important;white-space:nowrap!important;box-shadow:none!important;transition:all .18s ease!important;}}
.top-nav a.nav-server:hover,.top-nav a:not(.brand-mark):hover{{transform:translateY(-1px)!important;border-color:rgba(81,222,255,.42)!important;background:rgba(24,83,104,.34)!important;color:#effcff!important;}}
.top-nav .nav-logout{{flex:0 0 auto!important;margin:0!important;}}.top-nav .nav-logout-button{{min-height:36px!important;padding:8px 12px!important;border:1px solid rgba(255,117,139,.2)!important;border-radius:10px!important;background:rgba(111,35,54,.18)!important;color:#ffadba!important;font-size:11px!important;}}
.module-nav{{position:fixed!important;z-index:40!important;top:76px!important;left:0!important;bottom:0!important;width:254px!important;height:auto!important;max-height:none!important;display:flex!important;flex-direction:column!important;align-items:stretch!important;flex-wrap:nowrap!important;gap:4px!important;overflow-x:hidden!important;overflow-y:auto!important;margin:0!important;padding:20px 13px 30px!important;border:0!important;border-right:1px solid rgba(91,192,226,.16)!important;border-radius:0!important;background:linear-gradient(180deg,rgba(8,21,34,.98),rgba(5,13,23,.99))!important;box-shadow:12px 0 38px rgba(0,0,0,.2)!important;scrollbar-width:thin!important;}}
.module-nav-title{{padding:8px 10px 13px!important;color:#73e5ff!important;font-size:10px!important;font-weight:950!important;letter-spacing:1.8px!important;}}.module-nav-title::before{{content:"◈ "!important;color:#b0f4ff!important;}}
.module-search-label{{margin:0 7px 5px!important;color:#7696aa!important;font-size:9px!important;font-weight:900!important;letter-spacing:1px!important;text-transform:uppercase!important;}}
.module-nav-search{{width:100%!important;margin:0 0 12px!important;padding:10px 12px!important;border:1px solid rgba(100,196,226,.17)!important;border-radius:10px!important;background:rgba(2,10,18,.78)!important;color:#e9faff!important;font-size:12px!important;}}
.module-nav-list{{display:flex!important;flex-direction:column!important;gap:3px!important;width:100%!important;}}
.module-nav-group-title{{margin-top:13px!important;padding:12px 9px 5px!important;border-top:1px solid rgba(91,192,226,.12)!important;color:#59b9d5!important;font-size:9px!important;font-weight:950!important;letter-spacing:1.25px!important;}}
.module-nav-link{{display:flex!important;align-items:center!important;width:100%!important;min-height:36px!important;padding:8px 10px!important;border:1px solid transparent!important;border-radius:9px!important;background:transparent!important;color:#9bb4c5!important;font-size:11px!important;font-weight:650!important;line-height:1.4!important;text-decoration:none!important;white-space:normal!important;transition:all .16s ease!important;}}
.module-nav-link:hover{{transform:translateX(2px)!important;border-color:rgba(82,211,242,.16)!important;background:rgba(30,119,145,.13)!important;color:#e8faff!important;}}
.module-nav-link.is-active,.module-nav-link[aria-current="page"]{{border-color:rgba(82,218,250,.25)!important;background:linear-gradient(100deg,rgba(22,169,207,.19),rgba(28,92,139,.08))!important;color:#a8f0ff!important;box-shadow:inset 3px 0 #53dfff,0 0 17px rgba(35,187,226,.06)!important;}}
main{{position:relative!important;z-index:1!important;width:100%!important;max-width:1480px!important;min-width:0!important;margin:28px auto!important;padding:0 clamp(20px,3vw,42px) 58px!important;}}
main>h1{{margin:0 0 10px!important;color:#f1faff!important;font-size:clamp(28px,3vw,40px)!important;font-weight:900!important;letter-spacing:-1.1px!important;line-height:1.12!important;}}main>p.muted{{max-width:900px!important;margin:0 0 22px!important;color:#91a9bc!important;line-height:1.7!important;}}
h1,h2,h3{{color:#eaf7ff!important;line-height:1.25!important;letter-spacing:-.35px!important;}}h2{{font-size:19px!important;font-weight:850!important;}}h3{{color:#83dff5!important;font-size:11px!important;font-weight:900!important;letter-spacing:1.15px!important;}}
.card,.dashboard-metric,.command-group{{position:relative!important;min-width:0!important;overflow:hidden!important;border:1px solid rgba(101,188,220,.15)!important;border-radius:16px!important;background:linear-gradient(145deg,rgba(13,31,49,.96),rgba(8,19,33,.98))!important;box-shadow:0 14px 38px rgba(0,0,0,.2),inset 0 1px rgba(255,255,255,.025)!important;backdrop-filter:blur(12px)!important;transition:transform .2s ease,border-color .2s ease,box-shadow .2s ease!important;}}
.card::before{{height:1px!important;background:linear-gradient(90deg,#53ddff,rgba(91,141,255,.42),transparent)!important;opacity:.85!important;}}.card::after{{background:rgba(35,176,218,.07)!important;filter:blur(30px)!important;}}
.card:hover{{border-color:rgba(88,214,245,.28)!important;box-shadow:0 18px 44px rgba(0,0,0,.27),0 0 24px rgba(45,180,224,.045)!important;}}.card p,.card li{{color:#a1b6c8!important;line-height:1.68!important;}}
.grid{{gap:15px!important;}}.grid>a.card{{text-decoration:none!important;}}.grid>a.card:hover{{transform:translateY(-3px)!important;}}
.iw-hero{{position:relative!important;isolation:isolate!important;overflow:hidden!important;padding:clamp(24px,4vw,42px)!important;border:1px solid rgba(86,212,246,.25)!important;border-radius:21px!important;background:radial-gradient(ellipse at 88% 8%,rgba(0,190,255,.19),transparent 39%),radial-gradient(ellipse at 8% 100%,rgba(86,104,255,.1),transparent 38%),linear-gradient(130deg,#102b43,#0a1a2c 62%,#111b36)!important;box-shadow:0 22px 56px rgba(0,0,0,.24)!important;}}
.iw-hero h1{{max-width:850px!important;font-size:clamp(29px,4vw,45px)!important;line-height:1.08!important;letter-spacing:-1.4px!important;}}.iw-hero p{{max-width:780px!important;color:#b5ccdc!important;}}.iw-kicker,.iw-hero small{{color:#83eaff!important;font-size:10px!important;font-weight:950!important;letter-spacing:1.6px!important;}}
.iw-metrics{{gap:12px!important;}}.iw-metrics>div{{min-width:0!important;border:1px solid rgba(102,194,226,.16)!important;border-radius:13px!important;background:rgba(4,17,30,.54)!important;}}.iw-metrics strong,.dashboard-metric strong{{color:#a6edff!important;font-variant-numeric:tabular-nums!important;}}
.iw-category{{padding:20px!important;border:1px solid rgba(100,189,220,.14)!important;border-radius:16px!important;background:linear-gradient(145deg,rgba(12,30,47,.78),rgba(7,18,31,.7))!important;}}
.iw-module-card,.iw-popular-card{{min-height:108px!important;padding:17px!important;border:1px solid rgba(102,194,226,.16)!important;border-radius:12px!important;background:linear-gradient(140deg,rgba(15,48,68,.65),rgba(7,21,36,.85))!important;}}.iw-module-card:hover,.iw-popular-card:hover{{transform:translateY(-2px)!important;border-color:rgba(87,221,255,.4)!important;background:rgba(21,83,107,.26)!important;}}
.iw-icon{{border:1px solid rgba(84,212,244,.15)!important;background:rgba(26,156,190,.12)!important;color:#83eaff!important;}}.iw-module-card strong,.iw-popular-card strong{{color:#e9faff!important;}}.iw-module-card small,.iw-popular-card small{{color:#8eabba!important;}}
.pill{{border:1px solid rgba(82,215,247,.22)!important;border-radius:99px!important;background:rgba(24,153,190,.1)!important;color:#8ceaff!important;font-size:9px!important;font-weight:950!important;letter-spacing:1.1px!important;}}
.notice{{border:1px solid rgba(86,203,234,.18)!important;border-radius:12px!important;background:linear-gradient(110deg,rgba(17,119,151,.13),rgba(63,80,155,.07))!important;color:#c3dce9!important;box-shadow:inset 3px 0 rgba(87,220,255,.45)!important;}}
button,.button{{min-height:40px!important;padding:10px 15px!important;border:1px solid rgba(104,226,255,.24)!important;border-radius:10px!important;background:linear-gradient(115deg,#087fa5,#126c9b)!important;color:#f1fcff!important;font-size:12px!important;font-weight:850!important;box-shadow:0 7px 20px rgba(0,128,172,.15)!important;transition:transform .18s ease,border-color .18s ease,filter .18s ease,box-shadow .18s ease!important;}}
button:hover,.button:hover{{transform:translateY(-1px)!important;filter:brightness(1.12)!important;border-color:rgba(104,226,255,.44)!important;box-shadow:0 10px 25px rgba(0,154,200,.2)!important;}}button.secondary,.button.secondary{{border-color:rgba(115,174,205,.18)!important;background:rgba(21,44,63,.82)!important;color:#c6e0ed!important;box-shadow:none!important;}}button.danger,.button.danger{{border-color:rgba(255,115,143,.22)!important;background:linear-gradient(115deg,#96324c,#64253e)!important;color:#fff!important;}}
input[type=text],input[type=password],input[type=search],input[type=number],input[type=email],input[type=date],input[type=time],input[type=url],input[type=tel],select,textarea,form input:not([type=checkbox]):not([type=radio]):not([type=hidden]){{width:100%!important;max-width:100%!important;min-height:41px!important;padding:10px 12px!important;border:1px solid rgba(103,188,220,.18)!important;border-radius:10px!important;background:rgba(3,13,24,.82)!important;color:#eaf7ff!important;font:inherit!important;}}
input:focus,select:focus,textarea:focus{{border-color:rgba(81,218,255,.62)!important;box-shadow:0 0 0 3px rgba(61,195,231,.1)!important;outline:none!important;}}input::placeholder,textarea::placeholder{{color:#67869b!important;}}
label{{color:#b4cad8!important;font-size:12px!important;font-weight:750!important;line-height:1.55!important;}}form label{{margin:13px 0 6px!important;}}form .check,.role-option{{border:1px solid rgba(104,190,220,.14)!important;border-radius:10px!important;background:rgba(15,65,87,.1)!important;}}input[type=checkbox],input[type=radio]{{accent-color:#55dcff!important;}}
.section-nav{{gap:7px!important;padding:10px!important;border:1px solid rgba(101,188,220,.14)!important;border-radius:13px!important;background:rgba(7,21,35,.76)!important;}}.section-nav a{{border:1px solid transparent!important;border-radius:9px!important;background:rgba(21,73,95,.18)!important;color:#a9d8e9!important;font-size:11px!important;}}
table{{width:100%!important;border:1px solid rgba(100,187,220,.14)!important;border-radius:12px!important;background:rgba(3,14,25,.45)!important;}}th{{background:rgba(21,95,121,.24)!important;color:#91e7f7!important;font-size:10px!important;font-weight:900!important;letter-spacing:.8px!important;text-transform:uppercase!important;}}td,th{{padding:11px 13px!important;border-bottom:1px solid rgba(100,187,220,.1)!important;}}tr:hover td{{background:rgba(34,150,182,.045)!important;}}
code{{border:1px solid rgba(103,188,220,.15)!important;border-radius:7px!important;background:#061321!important;color:#8ceaff!important;}}:focus-visible{{outline:2px solid #65e5ff!important;outline-offset:3px!important;}}footer{{color:#66849a!important;}}
@media(max-width:1100px){{.top-nav{{padding:0 16px!important;gap:7px!important;}}.top-nav::after{{display:none!important;}}.cursor-controls{{display:none!important;}}}}
@media(max-width:899px){{body{{padding:70px 0 0!important;}}.top-nav{{height:70px!important;padding:0 13px!important;}}.top-nav .brand-mark{{font-size:14px!important;}}.top-nav .brand-mark .muted{{display:none!important;}}.module-nav{{position:relative!important;top:auto!important;left:auto!important;bottom:auto!important;width:auto!important;height:auto!important;max-height:270px!important;margin:0 12px 14px!important;padding:12px!important;border:1px solid rgba(91,192,226,.16)!important;border-radius:14px!important;}}.module-nav-list{{display:flex!important;flex-direction:row!important;flex-wrap:wrap!important;gap:4px!important;}}.module-nav-group-title{{flex:0 0 100%!important;margin-top:8px!important;}}.module-nav-link{{flex:0 0 auto!important;width:auto!important;min-height:32px!important;white-space:nowrap!important;}}main{{margin:0 auto!important;padding:18px 16px 45px!important;}}}}
@media(max-width:560px){{body{{padding-top:62px!important;}}.top-nav{{height:62px!important;padding:0 8px!important;gap:5px!important;}}.top-nav .brand-mark{{font-size:12px!important;letter-spacing:1px!important;}}.top-nav a.nav-server,.top-nav a:not(.brand-mark){{min-height:32px!important;padding:6px 8px!important;font-size:9px!important;}}.top-nav .nav-logout-button{{min-height:32px!important;padding:6px 8px!important;font-size:9px!important;}}.module-nav{{max-height:230px!important;margin:0 7px 10px!important;padding:9px!important;}}.module-nav-title{{padding:5px 7px 9px!important;}}main{{padding:14px 10px 38px!important;}}.card{{padding:16px!important;border-radius:13px!important;}}.iw-hero{{padding:22px 17px!important;border-radius:16px!important;}}.iw-hero h1{{font-size:27px!important;}}.iw-metrics{{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:8px!important;}}.iw-metrics>div{{padding:11px!important;}}.iw-metrics strong{{font-size:21px!important;}}.iw-card-grid{{grid-template-columns:1fr!important;}}.iw-heading{{align-items:flex-start!important;flex-direction:column!important;}}.grid{{grid-template-columns:1fr!important;}}}}
@media(prefers-reduced-motion:reduce){{html{{scroll-behavior:auto!important;}}body::before{{display:none!important;}}.card,.iw-module-card,.iw-popular-card,button,.button,.module-nav-link{{transition:none!important;}}.card:hover,button:hover,.button:hover{{transform:none!important;}}#iw-animated-cursor,.iw-spark{{display:none!important;}}}}



/* IRONWOLF // FULL-SITE VISUAL SYSTEM — applies across every dashboard route */
:root{{--bg:#050b16;--panel:#0d1929;--panel2:#11243a;--text:#eaf6ff;--muted:#91a9bf;--accent:#50e4ff;--accent2:#a5f2ff;--border:rgba(91,211,245,.19);--shadow:0 24px 70px rgba(0,0,0,.38);--glow:rgba(42,191,238,.16);}}
html{{background:#050b16;}}
body{{background:radial-gradient(ellipse at 12% -8%,rgba(0,205,255,.19),transparent 31%),radial-gradient(ellipse at 92% 8%,rgba(92,88,255,.16),transparent 28%),radial-gradient(ellipse at 50% 110%,rgba(0,145,190,.09),transparent 40%),linear-gradient(145deg,#071321 0%,#050b16 55%,#080d1b 100%)!important;background-attachment:fixed!important;}}
.top-nav{{position:sticky!important;top:0!important;z-index:100!important;min-height:76px!important;padding:13px clamp(18px,4vw,56px)!important;gap:12px!important;border-bottom:1px solid rgba(92,222,255,.2)!important;background:rgba(5,14,26,.88)!important;backdrop-filter:blur(24px) saturate(150%)!important;box-shadow:0 12px 40px rgba(0,0,0,.28),0 1px rgba(255,255,255,.035) inset!important;}}
.top-nav .brand-mark{{font-size:20px!important;font-weight:1000!important;letter-spacing:2px!important;color:#effcff!important;text-shadow:0 0 24px rgba(68,221,255,.3)!important;}}
.top-nav a.nav-server,.top-nav a.nav-admin-premium,.top-nav>a:not(.brand-mark){{padding:9px 13px!important;border:1px solid rgba(95,203,235,.2)!important;border-radius:12px!important;background:linear-gradient(145deg,rgba(23,57,79,.78),rgba(12,30,48,.84))!important;color:#cceeff!important;font-size:12px!important;font-weight:850!important;}}
.top-nav a.nav-server:hover,.top-nav a.nav-admin-premium:hover{{border-color:rgba(82,225,255,.65)!important;background:rgba(28,103,135,.38)!important;box-shadow:0 0 22px rgba(43,190,235,.15)!important;}}
main{{max-width:1480px!important;margin:0 auto!important;padding:42px clamp(18px,4vw,58px) 76px!important;}}
main>h1{{font-size:clamp(32px,4vw,48px)!important;font-weight:950!important;letter-spacing:-1.6px!important;color:#f1fbff!important;text-shadow:0 8px 35px rgba(47,199,245,.12)!important;}}
main>h2,.dashboard-group-title{{margin:34px 0 16px!important;font-size:clamp(19px,2vw,25px)!important;font-weight:900!important;letter-spacing:-.55px!important;color:#e5f7ff!important;}}
.card{{position:relative!important;isolation:isolate!important;padding:clamp(20px,2.4vw,30px)!important;margin:18px 0!important;border:1px solid rgba(101,188,222,.2)!important;border-radius:22px!important;background:linear-gradient(145deg,rgba(15,34,53,.96),rgba(8,19,33,.97))!important;box-shadow:0 18px 54px rgba(0,0,0,.27),inset 0 1px rgba(255,255,255,.035)!important;backdrop-filter:blur(18px)!important;}}
.card::before{{height:2px!important;background:linear-gradient(90deg,#50e4ff,#668bff 48%,rgba(167,107,255,.2),transparent)!important;opacity:1!important;}}
.card::after{{right:-85px!important;top:-110px!important;width:220px!important;height:220px!important;background:radial-gradient(circle,rgba(48,195,242,.12),transparent 70%)!important;filter:none!important;}}
.card h2{{color:#eaf8ff!important;font-weight:900!important;}}
.card h3{{color:#72eaff!important;font-size:12px!important;letter-spacing:1.35px!important;}}
.grid{{gap:18px!important;}}
.grid>a.card,.dashboard-card{{min-height:164px!important;border-color:rgba(94,194,228,.22)!important;transition:transform .2s ease,border-color .2s ease,box-shadow .2s ease!important;}}
.grid>a.card:hover,.dashboard-card:hover{{transform:translateY(-4px)!important;border-color:rgba(83,222,255,.55)!important;box-shadow:0 24px 60px rgba(0,0,0,.36),0 0 25px rgba(41,184,229,.08)!important;}}
.dashboard-metric{{border:1px solid rgba(89,207,239,.22)!important;border-radius:17px!important;padding:19px!important;background:linear-gradient(145deg,rgba(18,48,69,.82),rgba(9,24,41,.9))!important;box-shadow:inset 0 1px rgba(255,255,255,.035)!important;}}
.dashboard-metric strong{{color:#82efff!important;font-size:clamp(25px,3vw,34px)!important;font-weight:950!important;}}
button,.button,input[type=submit],input[type=button]{{min-height:42px!important;border:1px solid rgba(104,224,255,.36)!important;border-radius:12px!important;background:linear-gradient(115deg,#37c9e8,#477ff0)!important;color:#041321!important;font-weight:900!important;letter-spacing:.1px!important;box-shadow:0 8px 24px rgba(39,165,220,.16)!important;transition:transform .18s ease,filter .18s ease,box-shadow .18s ease!important;}}
button:hover,.button:hover,input[type=submit]:hover,input[type=button]:hover{{transform:translateY(-2px)!important;filter:brightness(1.1)!important;box-shadow:0 12px 30px rgba(39,165,220,.24)!important;}}
button.secondary,.button.secondary{{border-color:rgba(111,194,226,.23)!important;background:linear-gradient(145deg,#18334b,#102338)!important;color:#d9f4ff!important;box-shadow:none!important;}}
button.danger,.button.danger{{background:linear-gradient(115deg,#e45b75,#a93257)!important;color:#fff!important;}}
input[type=text],input[type=password],input[type=search],input[type=email],input[type=number],select,textarea{{min-height:44px!important;border:1px solid rgba(103,185,219,.24)!important;border-radius:12px!important;background:rgba(4,14,25,.86)!important;color:#eaf8ff!important;}}
input:focus,select:focus,textarea:focus{{border-color:#4edfff!important;box-shadow:0 0 0 3px rgba(60,204,240,.12),0 0 24px rgba(52,189,233,.08)!important;}}
label{{color:#c8e5f4!important;font-weight:800!important;}}
table{{border-collapse:separate!important;border-spacing:0!important;overflow:hidden!important;border:1px solid rgba(92,193,226,.19)!important;border-radius:15px!important;background:rgba(7,20,34,.55)!important;}}
th{{background:rgba(30,79,105,.55)!important;color:#bcefff!important;font-size:11px!important;text-transform:uppercase!important;letter-spacing:.8px!important;}}
td,th{{border-color:rgba(100,182,214,.12)!important;padding:12px 14px!important;}}
tr:hover td{{background:rgba(47,164,203,.055)!important;}}
.module-nav{{border:1px solid rgba(91,200,232,.2)!important;border-radius:18px!important;overflow:hidden!important;box-shadow:0 16px 40px rgba(0,0,0,.24)!important;}}
.module-nav-link{{border:1px solid transparent!important;color:#a9c5d8!important;}}
.module-nav-link:hover{{background:rgba(42,147,183,.13)!important;color:#e4faff!important;}}
.module-nav-link.is-active,.module-nav-link.active,.module-nav-link[aria-current="page"]{{border-color:rgba(86,222,255,.32)!important;background:linear-gradient(100deg,rgba(49,189,224,.2),rgba(61,106,177,.12))!important;color:#a6f1ff!important;box-shadow:inset 3px 0 #55dfff!important;}}
.pill{{border:1px solid rgba(81,221,255,.28)!important;border-radius:999px!important;background:rgba(39,175,211,.1)!important;color:#8cecff!important;font-size:10px!important;font-weight:900!important;letter-spacing:1px!important;}}
.notice{{border:1px solid rgba(89,201,232,.2)!important;border-left:3px solid #50dfff!important;border-radius:13px!important;background:rgba(8,28,44,.78)!important;color:#c8e7f4!important;padding:14px 17px!important;}}
hr{{border:0!important;border-top:1px solid rgba(100,190,222,.17)!important;}}
@media(max-width:850px){{.top-nav{{min-height:64px!important;padding:10px 14px!important;}}main{{padding:26px 15px 50px!important;}}.card{{border-radius:17px!important;padding:19px!important;}}}}
@media(prefers-reduced-motion:reduce){{*,*::before,*::after{{scroll-behavior:auto!important;transition:none!important;}}}}

/* IRONWOLF // LANDING + DASHBOARD REDESIGN — strong structural visual hierarchy */
main:has(.hero){{max-width:1380px!important;padding-top:34px!important;}}
.hero.card{{isolation:isolate!important;min-height:320px!important;padding:clamp(28px,5vw,58px)!important;margin:18px 0 30px!important;border:1px solid rgba(79,218,255,.32)!important;border-radius:26px!important;background:radial-gradient(ellipse at 86% 12%,rgba(0,218,255,.22),transparent 34%),radial-gradient(ellipse at 4% 100%,rgba(76,93,255,.18),transparent 38%),linear-gradient(125deg,#102b40 0%,#0b1c2d 52%,#0a1422 100%)!important;box-shadow:0 28px 80px rgba(0,0,0,.4),inset 0 1px rgba(255,255,255,.045)!important;}}
.hero.card::before{{height:3px!important;background:linear-gradient(90deg,#50e6ff,#688bff,#a76bff,transparent)!important;opacity:1!important;}}
.hero.card::after{{right:-70px!important;top:-95px!important;width:330px!important;height:330px!important;background:radial-gradient(circle,rgba(49,205,255,.18),rgba(67,104,255,.06) 48%,transparent 70%)!important;filter:none!important;}}
.hero.card h1{{max-width:850px!important;margin:15px 0 16px!important;font-size:clamp(36px,5.4vw,62px)!important;font-weight:950!important;letter-spacing:-2px!important;line-height:1.04!important;text-wrap:balance!important;color:#f2fbff!important;text-shadow:0 8px 36px rgba(64,204,255,.13)!important;}}
.hero.card>p{{max-width:760px!important;font-size:clamp(15px,1.5vw,18px)!important;line-height:1.75!important;color:#b8d2e3!important;}}
.hero .pill{{padding:8px 13px!important;border:1px solid rgba(90,229,255,.35)!important;background:rgba(38,192,226,.1)!important;color:#85edff!important;font-size:10px!important;letter-spacing:1.5px!important;}}
.hero .notice{{max-width:850px!important;margin:20px 0!important;padding:15px 18px!important;border:1px solid rgba(95,208,235,.19)!important;border-left:3px solid #55dfff!important;border-radius:13px!important;background:rgba(3,14,25,.52)!important;color:#c7e1ef!important;}}
.hero .button,.hero a.button{{min-height:46px!important;margin:10px 8px 0 0!important;padding:12px 18px!important;border:1px solid rgba(102,229,255,.42)!important;border-radius:12px!important;background:linear-gradient(115deg,#49d9f4,#4387f4)!important;color:#03121d!important;font-size:12px!important;font-weight:950!important;box-shadow:0 9px 26px rgba(45,180,236,.18)!important;}}
.hero .button.secondary,.hero a.button.secondary{{border-color:rgba(117,194,225,.2)!important;background:rgba(20,52,73,.8)!important;color:#d4efff!important;box-shadow:none!important;}}
main:has(.server-card)>h2{{display:flex!important;align-items:center!important;gap:12px!important;margin:28px 0 14px!important;font-size:clamp(20px,2.2vw,27px)!important;font-weight:950!important;letter-spacing:-.6px!important;color:#eaf8ff!important;}}
main:has(.server-card)>.grid{{grid-template-columns:repeat(auto-fill,minmax(min(100%,310px),1fr))!important;gap:17px!important;align-items:stretch!important;}}
.server-card{{position:relative!important;isolation:isolate!important;display:flex!important;flex-direction:column!important;align-items:stretch!important;min-height:220px!important;padding:22px!important;margin:0!important;overflow:hidden!important;border:1px solid rgba(99,191,224,.2)!important;border-radius:19px!important;background:linear-gradient(145deg,rgba(15,35,53,.97),rgba(8,19,32,.98))!important;box-shadow:0 14px 38px rgba(0,0,0,.22)!important;text-decoration:none!important;transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease!important;}}
.server-card::before{{height:2px!important;background:linear-gradient(90deg,#56e3ff,#6d8dff,transparent)!important;opacity:.85!important;}}
.server-card::after{{right:-90px!important;top:-105px!important;width:210px!important;height:210px!important;background:radial-gradient(circle,rgba(57,187,238,.13),transparent 70%)!important;filter:none!important;}}
.server-card:hover{{transform:translateY(-5px)!important;border-color:rgba(87,221,255,.55)!important;box-shadow:0 24px 54px rgba(0,0,0,.36),0 0 28px rgba(47,185,235,.08)!important;}}
.server-card>div:first-child{{position:relative!important;z-index:1!important;min-height:78px!important;}}
.server-card img,.server-card>div:first-child>div[aria-hidden="true"]{{width:66px!important;height:66px!important;border:1px solid rgba(116,217,245,.25)!important;border-radius:17px!important;box-shadow:0 8px 24px rgba(0,0,0,.28)!important;}}
.server-card h2{{margin:8px 0 0!important;color:#f0f9ff!important;font-size:18px!important;font-weight:900!important;letter-spacing:-.3px!important;}}
.server-card p{{position:relative!important;z-index:1!important;margin:14px 0 18px!important;color:#91aec2!important;font-size:12px!important;line-height:1.65!important;}}
.server-card>strong{{position:relative!important;z-index:1!important;display:inline-flex!important;align-items:center!important;gap:8px!important;align-self:flex-start!important;margin-top:auto!important;padding:9px 12px!important;border:1px solid rgba(82,218,255,.23)!important;border-radius:10px!important;background:rgba(33,147,185,.12)!important;color:#8cecff!important;font-size:11px!important;font-weight:950!important;}}
.server-card .pill{{display:inline-flex!important;padding:5px 8px!important;border:1px solid rgba(78,232,181,.2)!important;border-radius:99px!important;background:rgba(38,194,143,.08)!important;color:#7cebc0!important;font-size:9px!important;letter-spacing:.8px!important;}}
main:has(.module-nav){{max-width:1500px!important;padding-top:26px!important;}}
.module-nav{{border-right:1px solid rgba(83,203,235,.23)!important;background:linear-gradient(180deg,#091a29 0%,#07111d 100%)!important;}}
.module-nav-title{{margin-bottom:10px!important;padding:12px!important;border:1px solid rgba(83,203,235,.16)!important;border-radius:12px!important;background:linear-gradient(110deg,rgba(29,126,160,.17),rgba(33,66,113,.12))!important;}}
.module-nav-link{{min-height:40px!important;margin:2px 0!important;padding:9px 12px!important;border-radius:10px!important;font-size:12px!important;}}
.module-nav-link.is-active,.module-nav-link.active,.module-nav-link[aria-current="page"]{{border-color:rgba(86,222,255,.35)!important;background:linear-gradient(100deg,rgba(49,189,224,.2),rgba(61,106,177,.12))!important;color:#a6f1ff!important;box-shadow:inset 3px 0 #55dfff,0 5px 20px rgba(0,0,0,.16)!important;}}
@media(max-width:899px){{main:has(.hero){{padding-top:18px!important;}}.hero.card{{min-height:0!important;padding:25px 20px!important;border-radius:18px!important;}}.hero.card h1{{font-size:clamp(32px,8vw,46px)!important;letter-spacing:-1.2px!important;}}.server-card{{min-height:195px!important;}}}}
@media(prefers-reduced-motion:reduce){{.server-card,.hero .button{{transition:none!important;}}}}


/* IRONWOLF // GLOBAL HEADER + PAGE OFFSET FIX */
body{{padding-top:76px!important;}}
body:not(:has(.module-nav)){{padding-left:0!important;}}
.top-nav{{position:fixed!important;top:0!important;left:0!important;right:0!important;inset:0 0 auto 0!important;width:100%!important;max-width:none!important;height:76px!important;min-height:76px!important;margin:0!important;padding:0 clamp(16px,2.4vw,38px)!important;box-sizing:border-box!important;display:flex!important;align-items:center!important;flex-wrap:nowrap!important;gap:10px!important;z-index:1000!important;border:0!important;border-bottom:1px solid rgba(89,207,239,.22)!important;border-radius:0!important;background:rgba(4,11,21,.94)!important;backdrop-filter:blur(24px) saturate(150%)!important;box-shadow:0 12px 38px rgba(0,0,0,.32)!important;overflow-x:auto!important;overflow-y:hidden!important;}}
.top-nav .brand-mark{{flex:0 0 auto!important;margin:0 auto 0 0!important;}}
.top-nav .nav-logout{{flex:0 0 auto!important;margin:0!important;}}
.top-nav .cursor-controls{{flex:0 0 auto!important;}}
main{{position:relative!important;z-index:1!important;}}
@media(max-width:899px){{
 body{{padding:70px 0 0!important;}}
 .top-nav{{height:70px!important;min-height:70px!important;padding:0 13px!important;gap:7px!important;}}
}}
@media(max-width:560px){{
 body{{padding:62px 0 0!important;}}
 .top-nav{{height:62px!important;min-height:62px!important;padding:0 8px!important;gap:5px!important;}}
}}


/* IRONWOLF // MODULE SIDEBAR SCROLL FIX */
.module-nav{{overflow-y:auto!important;overflow-x:hidden!important;overscroll-behavior-y:contain!important;-webkit-overflow-scrolling:touch!important;scrollbar-width:thin!important;scrollbar-color:#3b829e rgba(8,19,31,.35)!important;}}
.module-nav-list{{min-height:0!important;}}
.module-nav{{scroll-padding-block:16px!important;}}


/* IRONWOLF // STARRY WOLF COMMAND UI */
:root{{--bg:#101a31;--panel:#1a2a48;--panel2:#223858;--text:#f4f8ff;--muted:#b5c8e3;--accent:#9cecff;--accent2:#e1f8ff;--border:rgba(160,218,255,.34);--shadow:0 22px 65px rgba(2,9,25,.38);--glow:rgba(103,198,255,.24);}}
body{{background:radial-gradient(ellipse at 50% -12%,rgba(113,190,255,.36),transparent 42%),radial-gradient(ellipse at 8% 30%,rgba(107,157,255,.2),transparent 34%),radial-gradient(ellipse at 92% 18%,rgba(143,226,255,.19),transparent 32%),linear-gradient(180deg,#172746 0%,#101b33 52%,#0b1428 100%)!important;background-attachment:fixed!important;}}
body::before{{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;opacity:.72;background-image:radial-gradient(2px 2px at 7% 13%,#fff 45%,transparent 60%),radial-gradient(1.5px 1.5px at 18% 72%,#dff8ff 45%,transparent 60%),radial-gradient(2px 2px at 29% 34%,#fff 45%,transparent 60%),radial-gradient(1px 1px at 41% 86%,#d9edff 45%,transparent 60%),radial-gradient(2px 2px at 53% 19%,#fff 45%,transparent 60%),radial-gradient(1.5px 1.5px at 64% 61%,#e6faff 45%,transparent 60%),radial-gradient(2px 2px at 77% 28%,#fff 45%,transparent 60%),radial-gradient(1px 1px at 89% 78%,#d9edff 45%,transparent 60%),radial-gradient(1.5px 1.5px at 96% 9%,#fff 45%,transparent 60%);background-size:380px 310px;animation:iwStarDrift 48s linear infinite;}}
body::after{{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;opacity:.36;background:radial-gradient(ellipse at 50% 0%,rgba(132,211,255,.2),transparent 58%),radial-gradient(ellipse at 80% 75%,rgba(101,148,255,.12),transparent 38%);animation:iwStarGlow 8s ease-in-out infinite alternate;}}
.top-nav{{background:linear-gradient(100deg,rgba(15,28,52,.96),rgba(27,48,78,.96),rgba(15,28,52,.96))!important;border-bottom:1px solid rgba(160,226,255,.42)!important;box-shadow:0 8px 34px rgba(2,9,25,.34),0 0 22px rgba(112,202,255,.12)!important;}}
.top-nav .brand-mark{{color:#f5fbff!important;letter-spacing:2px!important;text-shadow:0 0 18px rgba(137,224,255,.6)!important;}}
.top-nav .brand-mark::first-letter{{color:#a7efff!important;}}
nav a.nav-server,.top-nav a.nav-server{{background:linear-gradient(120deg,rgba(91,155,205,.24),rgba(62,100,154,.3))!important;border-color:rgba(163,222,255,.34)!important;color:#e3f7ff!important;}}
.card{{background:linear-gradient(145deg,rgba(34,54,86,.96),rgba(23,39,66,.98))!important;border:1px solid rgba(158,211,246,.32)!important;border-radius:17px!important;box-shadow:0 18px 48px rgba(2,9,25,.3),inset 0 1px rgba(229,247,255,.09)!important;}}
.card::before{{background:linear-gradient(90deg,rgba(167,235,255,.9),rgba(123,170,255,.18),transparent)!important;}}
h1,h2,h3{{color:#f3f9ff!important;text-shadow:0 0 18px rgba(135,207,255,.15);}}
p,.muted,small{{color:var(--muted);}}
button,.button{{border:1px solid rgba(170,228,255,.4)!important;box-shadow:0 5px 18px rgba(3,12,30,.24),0 0 14px rgba(110,196,255,.08)!important;}}
input,select,textarea{{background:rgba(10,22,43,.78)!important;color:#f4f9ff!important;border-color:rgba(157,207,244,.32)!important;}}
input::placeholder,textarea::placeholder{{color:#9eb4d0!important;}}
.pill,.badge{{background:rgba(117,190,238,.18)!important;border-color:rgba(161,221,255,.38)!important;color:#e6f8ff!important;}}
.module-nav{{background:linear-gradient(180deg,rgba(25,43,72,.98),rgba(15,28,50,.98))!important;border-color:rgba(154,212,248,.26)!important;}}
.module-nav a.active,.module-nav a[aria-current="page"]{{background:rgba(122,194,238,.2)!important;color:#f1fbff!important;box-shadow:inset 3px 0 #a5eaff,0 0 16px rgba(124,202,255,.12)!important;}}
.dashboard-metric{{background:linear-gradient(145deg,rgba(39,64,100,.96),rgba(23,41,70,.97))!important;border-color:rgba(157,215,251,.3)!important;}}
::selection{{background:rgba(144,222,255,.38);color:#fff;}}
@keyframes iwStarDrift{{from{{background-position:0 0,0 0,0 0,0 0,0 0,0 0,0 0,0 0,0 0;}}to{{background-position:0 310px,0 310px,0 310px,0 310px,0 310px,0 310px,0 310px,0 310px,0 310px;}}}}
@keyframes iwStarGlow{{0%{{opacity:.22;}}100%{{opacity:.5;}}}}
@media(prefers-reduced-motion:no-preference){{.card,.dashboard-card,button,.button{{transition:transform .24s ease,border-color .24s ease,box-shadow .24s ease!important;}}.grid>a.card:hover{{transform:translateY(-3px)!important;border-color:rgba(180,237,255,.62)!important;box-shadow:0 24px 60px rgba(2,9,25,.38),0 0 24px rgba(126,210,255,.14)!important;}}}}
@media(prefers-reduced-motion:reduce){{body::before,body::after{{animation:none!important;}}}}
 
{home_motion_css}
/* Unified IronWolf design system: one palette, one surface language, one control style. */
:root{{
  --iw-surface:var(--panel,#101d31);
  --iw-surface-raised:var(--panel2,#172842);
  --iw-control-bg:rgba(5,14,27,.82);
  --iw-radius:16px;
  --iw-radius-small:11px;
  --iw-focus:rgba(125,211,252,.22);
}}
body{{background:radial-gradient(ellipse at 12% 0%,var(--glow,rgba(56,189,248,.12)),transparent 38%),var(--bg,#08111f)!important;color:var(--text,#edf6ff);}}
.top-nav{{background:rgba(8,17,31,.96)!important;border-bottom:1px solid var(--border)!important;box-shadow:0 8px 26px rgba(0,0,0,.24)!important;}}
.module-nav{{background:linear-gradient(180deg,var(--iw-surface),var(--bg))!important;border-color:var(--border)!important;}}
.module-nav-link{{border-radius:10px!important;}}
.module-nav-link:hover,.module-nav-link.is-active,.module-nav-link[aria-current="page"]{{border-color:var(--accent)!important;}}
.card,.dashboard-metric,.command-group,.iw-module-card,.iw-popular-card,.scnx-panel{{background:linear-gradient(145deg,var(--iw-surface-raised),var(--iw-surface))!important;border:1px solid var(--border)!important;border-radius:var(--iw-radius)!important;box-shadow:0 12px 32px rgba(0,0,0,.22)!important;}}
.card::before{{background:linear-gradient(90deg,var(--accent),transparent)!important;}}
.card::after{{pointer-events:none;}}
.notice,.section-nav,.ticket-nav,.protection-group,.protection-card{{background:rgba(8,20,36,.72)!important;border:1px solid var(--border)!important;border-radius:var(--iw-radius-small)!important;}}
button,.button{{border:1px solid rgba(255,255,255,.12)!important;border-radius:var(--iw-radius-small)!important;background:var(--iw-btn-primary,linear-gradient(120deg,var(--accent),var(--accent2)))!important;color:#071321!important;box-shadow:0 6px 18px rgba(0,0,0,.2)!important;font-weight:850!important;}}
button.secondary,.button.secondary{{background:var(--iw-btn-secondary,#26364f)!important;color:var(--text)!important;border-color:var(--border)!important;box-shadow:none!important;}}
button.danger,.button.danger{{background:var(--iw-btn-danger,#a93257)!important;color:#fff!important;}}
button:disabled,.button[aria-disabled="true"]{{opacity:.48;cursor:not-allowed;transform:none!important;}}
input:not([type=checkbox]):not([type=radio]):not([type=color]):not([type=file]),select,textarea{{background:var(--iw-control-bg)!important;color:var(--text)!important;border:1px solid var(--border)!important;border-radius:var(--iw-radius-small)!important;}}
input:focus,select:focus,textarea:focus{{outline:none!important;border-color:var(--accent)!important;box-shadow:0 0 0 3px var(--iw-focus)!important;}}
label{{color:var(--text)!important;}}
h1,h2,h3{{color:var(--text);}}
table{{width:100%;border-collapse:collapse;border:1px solid var(--border);border-radius:12px;overflow:hidden;}}
th{{background:var(--iw-surface-raised);color:var(--text);}}
td,th{{border-bottom:1px solid var(--border);}}
a{{text-underline-offset:3px;}}
a:focus-visible,button:focus-visible,.button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{{outline:2px solid var(--accent)!important;outline-offset:3px;}}
@media(max-width:899px){{main{{padding-left:15px!important;padding-right:15px!important;}}.card{{padding:19px!important;}}}}
@media(prefers-reduced-motion:reduce){{*,*::before,*::after{{scroll-behavior:auto!important;transition:none!important;animation:none!important;}}}}
{page_styles_css}</style></head><body class="{home_motion_class}">{nav}<main id="main-content" tabindex="-1">{body}</main>
<aside class="iw-site-corner" aria-label="IronWolf website information">
  <a class="iw-copyright-toggle" href="/copyright">© Copyright</a>
  <a class="iw-corner-invite" href="https://discord.gg/KDKs5WPgaC" target="_blank" rel="noopener noreferrer">💬 Join our Discord</a>

{_selection_menu_script()}
<script>
(function(){{
 const picker=document.getElementById('iw-cursor-choice');if(!picker)return;
 const sizePicker=document.getElementById('iw-cursor-size');const sizeOutput=document.getElementById('iw-cursor-size-value');
 const art={{
 wolf:'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48"><defs><linearGradient id="wolfFur" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#f4fbff"/><stop offset=".55" stop-color="#9fc8ed"/><stop offset="1" stop-color="#527da9"/></linearGradient><linearGradient id="wolfMuzzle" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#eaf5ff"/><stop offset="1" stop-color="#8eaccb"/></linearGradient></defs><path d="M5 5 17 12 24 9 31 12 43 4 40 21 37 30 32 37 24 44 16 38 10 30 7 20Z" fill="url(#wolfFur)" stroke="#172a43" stroke-width="2" stroke-linejoin="round"/><path d="m8 10 8 7-5 1zm32-2-8 9 6-1z" fill="#263e5b"/><path d="m11 21 9 3-7 4zm26 0-9 3 7 4z" fill="#102239"/><path d="m13 22 6 2-5 2zm22 0-6 2 5 2z" fill="#70efff"/><path d="m18 29 6-3 6 3-6 8z" fill="url(#wolfMuzzle)" stroke="#314c68" stroke-width="1.2"/><path d="m21 29 3-2 3 2-3 2z" fill="#101c2d"/><path d="m19 36 5 2 5-2" fill="none" stroke="#233a55" stroke-width="1.5" stroke-linecap="round"/><path d="m16 13 3 5m13-5-3 5" stroke="#fff" stroke-opacity=".7" stroke-width="1.4" stroke-linecap="round"/></svg>',
 direwolf:'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48"><path d="m4 5 14 8 6-4 7 4 13-8-4 18-5 10-11 12-11-12-5-10Z" fill="#b8c4d5" stroke="#202d42" stroke-width="2" stroke-linejoin="round"/><path d="m8 10 10 9-7 1zm32 0-10 9 7 1z" fill="#384b64"/><path d="m10 24 10 1-8 6zm28 0-10 1 8 6z" fill="#17263c"/><path d="m13 24 6 1-5 3zm22 0-6 1 5 3z" fill="#ffcf68"/><path d="m18 31 6-3 6 3-6 9z" fill="#e4eaf0" stroke="#5d6b7e"/><path d="m21 31 3-2 3 2-3 2z" fill="#17263c"/><path d="m17 38 7 2 7-2" fill="none" stroke="#27394f" stroke-width="1.5"/></svg>',
 cyberwolf:'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48"><path d="m5 5 13 8 6-4 6 4 13-8-4 18-5 10-10 11-10-11-5-10Z" fill="#273b58" stroke="#68f4ff" stroke-width="1.7" stroke-linejoin="round"/><path d="m9 10 9 9-7 1zm30 0-9 9 7 1z" fill="#101b31" stroke="#68f4ff"/><path d="m11 24 9 1-7 5zm26 0-9 1 7 5z" fill="#081526"/><path d="m13 24 6 1-5 2zm22 0-6 1 5 2z" fill="#6dffff"/><path d="m18 31 6-3 6 3-6 8z" fill="#8cefff" stroke="#1a526c"/><path d="m21 31 3-2 3 2-3 2z" fill="#061323"/><path d="m17 13 4 5m10-5-4 5" stroke="#b6ffff" stroke-width="1.5"/><path d="M7 35h7m20 0h7M5 40h9m20 0h9" stroke="#49dff5" stroke-width="1.2" stroke-linecap="round"/></svg>',
 skeleton:'<svg xmlns="http://www.w3.org/2000/svg" width="36" height="36" viewBox="0 0 36 36"><path fill="#f3f0df" stroke="#263044" stroke-width="1.5" d="M18 3a12 12 0 0 0-7 21v7h14v-7A12 12 0 0 0 18 3Z"/><circle cx="13" cy="15" r="3.5" fill="#202b3e"/><circle cx="23" cy="15" r="3.5" fill="#202b3e"/><path fill="#202b3e" d="m18 18-3 5h6zM12 27h12v2H12zm2 4h2v3h-2zm6 0h2v3h-2z"/></svg>',
 tree:'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48"><path fill="#ffd75e" stroke="#684b16" stroke-width="1" d="m24 2 3 7 8 1-6 5 2 8-7-4-7 4 2-8-6-5 8-1z"/><path fill="#2fc47b" stroke="#135b45" stroke-width="1.5" d="m24 10-12 15h7L9 36h11v9h8v-9h11L29 25h7z"/><circle cx="17" cy="29" r="2" fill="#e94d5b"/><circle cx="31" cy="34" r="2" fill="#65baff"/><circle cx="24" cy="23" r="2" fill="#ffd75e"/></svg>',
 flame:'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48"><path d="M25 3c4 10-2 12 5 18 1-5 5-7 6-11 8 10 10 19 5 28-4 7-11 9-18 7C8 42 5 30 12 19c2 5 5 6 7 7C16 16 25 12 25 3Z" fill="#ff7b38" stroke="#8b2f32" stroke-width="1.5"/><path d="M25 23c2 5 7 7 5 13-1 4-4 6-8 5-6-2-7-8-3-13 1 3 3 4 4 4-1-4 1-6 2-9Z" fill="#ffe58a"/></svg>'
 }};

 function apply(name){{
  const value=(name==='default'||art[name])?name:'default';
  picker.value=value;
  document.documentElement.classList.toggle('iw-custom-cursor',value!=='default');
  // The DOM follower is updated after initialization and on selection changes.
 }}
 let saved='default';try{{saved=localStorage.getItem('ironwolf-cursor')||'default';}}catch(e){{}}
 apply(saved);
 // Animated DOM cursor keeps the selected artwork visible while moving, including on browsers
 // that do not support custom SVG cursor images.
 const follower=document.createElement('div');follower.id='iw-animated-cursor';
 follower.setAttribute('aria-hidden','true');
 const followerStyle=document.createElement('style');
 followerStyle.textContent='#iw-animated-cursor{{position:fixed;left:0;top:0;width:36px;height:36px;z-index:2147483647;pointer-events:none;display:none;transform:translate(-4px,-4px);filter:drop-shadow(0 0 8px rgba(139,157,255,.62));animation:iwCursorDrift 2.8s ease-in-out infinite;transform-origin:50% 55%;will-change:transform,filter}}#iw-animated-cursor svg{{display:block;width:36px;height:36px;transition:filter .2s ease}}#iw-animated-cursor.iw-over-link{{animation:iwCursorPounce .72s cubic-bezier(.2,.8,.25,1) infinite;filter:drop-shadow(0 0 15px rgba(91,235,255,1)) drop-shadow(0 0 25px rgba(91,235,255,.55))}}#iw-animated-cursor.iw-over-link:after{{content:"";position:absolute;inset:-7px;border:2px solid rgba(91,235,255,.85);border-radius:45% 55% 50% 50%;animation:iwCursorPulse .9s ease-out infinite;pointer-events:none}}@keyframes iwCursorDrift{{0%,100%{{transform:translate(-18%,-18%) rotate(-5deg) scale(.98);filter:drop-shadow(0 0 5px rgba(139,157,255,.45))}}50%{{transform:translate(-18%,-24%) rotate(5deg) scale(1.08);filter:drop-shadow(0 0 13px rgba(139,157,255,.95))}}}}@keyframes iwCursorPounce{{0%,100%{{transform:translate(-18%,-18%) rotate(-12deg) scale(.9)}}35%{{transform:translate(-18%,-34%) rotate(8deg) scale(1.22)}}65%{{transform:translate(-18%,-12%) rotate(-4deg) scale(1.08)}}}}@keyframes iwCursorPulse{{0%{{transform:scale(.72) rotate(0);opacity:.95}}100%{{transform:scale(1.55) rotate(90deg);opacity:0}}}}@media(hover:hover) and (pointer:fine){{html.iw-custom-cursor,html.iw-custom-cursor body,html.iw-custom-cursor body *{{cursor:none!important}}html.iw-custom-cursor #iw-animated-cursor{{display:block!important}}}}@media(prefers-reduced-motion:reduce){{#iw-animated-cursor{{animation:none!important}}}}';
 document.head.appendChild(followerStyle);document.body.appendChild(follower);
 const linkArt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" aria-hidden="true"><defs><linearGradient id="pawGlow" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#eaffff"/><stop offset=".55" stop-color="#67edff"/><stop offset="1" stop-color="#3187ff"/></linearGradient></defs><path d="M13 25c-4 0-7 4-7 8 0 4 3 7 7 6l5-2h12l5 2c4 1 7-2 7-6 0-4-3-8-7-8-4 0-5 3-8 3s-4-3-8-3Z" fill="url(#pawGlow)" stroke="#123b64" stroke-width="1.8"/><ellipse cx="10" cy="17" rx="4" ry="6" transform="rotate(-25 10 17)" fill="#9ff7ff" stroke="#123b64"/><ellipse cx="20" cy="11" rx="4" ry="6" transform="rotate(-8 20 11)" fill="#9ff7ff" stroke="#123b64"/><ellipse cx="30" cy="11" rx="4" ry="6" transform="rotate(8 30 11)" fill="#9ff7ff" stroke="#123b64"/><ellipse cx="39" cy="17" rx="4" ry="6" transform="rotate(25 39 17)" fill="#9ff7ff" stroke="#123b64"/><path d="m18 32 6 3 6-3" fill="none" stroke="#fff" stroke-width="1.4" stroke-linecap="round"/></svg>';
 let overInteractive=false;
 function setInteractiveState(target){{const active=!!(target&&target.closest&&target.closest('a,button,[role="button"],input[type="submit"],input[type="button"]'));if(active===overInteractive)return;overInteractive=active;follower.classList.toggle('iw-over-link',active);follower.innerHTML=active?linkArt:(art[picker.value]||art.wolf);applyCursorSize(cursorSize);}}
 follower.innerHTML=art[picker.value]||art.wolf;
 let cursorSize=48;try{{cursorSize=Math.max(24,Math.min(88,Number(localStorage.getItem('ironwolf-cursor-size'))||48));}}catch(e){{}}
 function applyCursorSize(value){{cursorSize=Math.max(24,Math.min(88,Number(value)||48));follower.style.setProperty('width',cursorSize+'px','important');follower.style.setProperty('height',cursorSize+'px','important');follower.querySelector('svg').style.setProperty('width',cursorSize+'px','important');follower.querySelector('svg').style.setProperty('height',cursorSize+'px','important');if(sizePicker)sizePicker.value=String(cursorSize);if(sizeOutput)sizeOutput.textContent=cursorSize+' px';try{{localStorage.setItem('ironwolf-cursor-size',String(cursorSize));}}catch(e){{}}}}
 applyCursorSize(cursorSize);
 if(sizePicker)sizePicker.addEventListener('input',function(){{applyCursorSize(this.value);}});
 function moveCursor(event){{
  if(event.pointerType==='touch')return;
  follower.style.left=event.clientX+'px';follower.style.top=event.clientY+'px';
 }}
 document.addEventListener('pointermove',moveCursor,{{passive:true}});
 document.addEventListener('mousemove',moveCursor,{{passive:true}});
 document.addEventListener('pointerover',function(event){{setInteractiveState(event.target);}},{{passive:true}});
 document.addEventListener('pointerout',function(event){{setInteractiveState(event.relatedTarget);}},{{passive:true}});
 picker.addEventListener('change',function(){{apply(this.value);if(this.value!=='default'&&!overInteractive){{follower.innerHTML=art[picker.value]||art.wolf;applyCursorSize(cursorSize);}}try{{localStorage.setItem('ironwolf-cursor',this.value);}}catch(e){{}}}});
 // Lightweight sparkle trail; capped and disabled for reduced-motion preferences.
 const reduce=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;
 const touch=window.matchMedia&&window.matchMedia('(pointer: coarse)').matches;
 if(!reduce&&!touch&&picker.value!=='default'){{
  let last=0,active=0;
  document.addEventListener('pointermove',function(event){{
   const now=performance.now();if(now-last<48||active>=14)return;last=now;active++;
   const spark=document.createElement('span');spark.className='iw-spark';
   spark.textContent=picker.value==='skeleton'?'✦':(picker.value==='tree'?'✧':(picker.value==='flame'?'✹':'✧'));
   spark.style.left=event.clientX+'px';spark.style.top=event.clientY+'px';
   if(picker.value==='tree')spark.style.color='#7be6a8';
   else if(picker.value==='skeleton')spark.style.color='#e8e4d5';
   else if(picker.value==='flame')spark.style.color='#ff9a55';
   else if(picker.value==='cyberwolf')spark.style.color='#68f4ff';
   else if(picker.value==='direwolf')spark.style.color='#ffd27a';
   document.body.appendChild(spark);
   spark.addEventListener('animationend',function(){{spark.remove();active=Math.max(0,active-1);}},{{once:true}});
  }},{{passive:true}});
 }}
}})();
</script><footer style="max-width:1240px;margin:0 auto;padding:0 24px 24px;text-align:center;color:#718096;font-size:12px;">IronWolf Website v{WEBSITE_VERSION}</footer></body></html>"""



def _selection_menu_script():
    """Add lightweight search to long select menus across every dashboard module."""
    return r"""<script>
(function () {
  document.querySelectorAll('select:not([multiple]):not([data-no-search])').forEach(function (select) {
    if (select.options.length < 7 || select.dataset.searchReady === '1') return;
    select.dataset.searchReady = '1';
    var wrap = document.createElement('div');
    wrap.className = 'select-search-wrap';
    var input = document.createElement('input');
    input.type = 'search';
    input.placeholder = 'Optionen suchen …';
    input.setAttribute('aria-label', 'Auswahloptionen durchsuchen');
    input.autocomplete = 'off';
    var count = document.createElement('small');
    count.className = 'select-search-count';
    wrap.appendChild(input);
    wrap.appendChild(count);
    select.parentNode.insertBefore(wrap, select);
    function filterOptions() {
      var query = input.value.trim().toLocaleLowerCase();
      var visible = 0;
      Array.prototype.forEach.call(select.options, function (option) {
        var match = !query || option.text.toLocaleLowerCase().indexOf(query) !== -1;
        option.hidden = !match;
        if (match) visible++;
      });
      count.textContent = query ? visible + ' passende Optionen' : select.options.length + ' Optionen';
    }
    input.addEventListener('input', filterOptions);
    filterOptions();
  });

  document.querySelectorAll('[data-role-picker]').forEach(function (picker) {
    var input = picker.querySelector('[data-role-search]');
    var options = Array.prototype.slice.call(picker.querySelectorAll('.role-option'));
    var count = picker.querySelector('[data-role-count]');
    var summary = picker.querySelector('[data-role-summary]');
    var clear = picker.querySelector('[data-role-clear]');
    var selectAll = picker.querySelector('[data-role-select-visible]');
    function update() {
      var query = input.value.trim().toLocaleLowerCase();
      var visible = 0;
      options.forEach(function (label) {
        var match = !query || label.dataset.search.indexOf(query) !== -1;
        label.hidden = !match;
        if (match) visible++;
      });
      var selected = options.filter(function (label) {
        return label.querySelector('input').checked;
      }).length;
      count.textContent = visible + ' Rollen angezeigt';
      summary.textContent = selected + ' selected';
    }
    input.addEventListener('input', update);
    options.forEach(function (label) {
      label.querySelector('input').addEventListener('change', update);
    });
    clear.addEventListener('click', function () {
      options.forEach(function (label) { label.querySelector('input').checked = false; });
      update();
    });
    if (selectAll) {
      selectAll.addEventListener('click', function () {
        options.forEach(function (label) {
          if (!label.hidden) label.querySelector('input').checked = true;
        });
        update();
      });
    }
    update();
  });
})();
</script>"""

def _module_command_footer():
    """Render the commands relevant to the current dashboard module at its bottom."""
    if request.method != "GET" or not _bot or not request.path.startswith("/guild/"):
        return ""
    parts = request.path.strip("/").split("/")
    if len(parts) != 3 or parts[2] in {"commands", "stats", "audit-log", "premium"}:
        return ""
    guild_id, slug = parts[1], parts[2]
    # Match dashboard modules to the command/cog names exposed by discord.py.
    terms_by_slug = {
        "automation": ("automation", "autom", "scheduled", "plan"),
        "birthdays": ("birthday", "geburtstag"),
        "economy": ("economy", "econom", "shop", "money", "currency", "wirtschaft"),
        "verification": ("verif", "verify", "registration", "anmeld", "ausweis"),
        "tickets": ("ticket", "support"),
        "messages": ("message", "nachricht", "panel", "button"),
        "actions": ("moderation", "moder", "security", "serverlogs", "controltools"),
    }
    terms = terms_by_slug.get(slug)
    if not terms:
        return ""
    try:
        records = _command_records(guild_id)
    except Exception:
        return ""
    matched = [
        item for item in records
        if any(term in (str(item.get("cog", "")) + " " + str(item.get("name", ""))).casefold() for term in terms)
    ]
    rows = []
    for item in matched:
        status = "🟢 Enabled" if item.get("enabled") else "🔴 Disabled"
        rows.append(
            '<div class="row"><div><strong><code>' + html.escape(item["name"]) +
            '</code></strong><br><small>' + html.escape(item.get("kind", "Befehl")) +
            ' · ' + html.escape(item.get("cog", "Allgemein")) +
            '</small></div><small>' + status + '</small></div>'
        )
    if not rows:
        content = '<p class="muted">No Discord commands could be matched to this module. View the full list under <a href="/guild/' + html.escape(guild_id) + '/commands">Commands &amp; Slash Commands</a>.</p>'
    else:
        content = '<p class="muted">Discord commands related to this module. Disabled commands are marked; manage them in the command overview.</p>' + ''.join(rows)
    return '<section class="card module-command-footer"><h2>⌘ Related Discord Commands</h2>' + content + '<p><a class="button secondary" href="/guild/' + html.escape(guild_id) + '/commands">Manage all commands →</a></p></section>'


def _module_navigation():
    """Render the English module sidebar on every server dashboard page."""
    if not request.path.startswith("/guild/"):
        return ""
    parts = request.path.strip("/").split("/")
    if len(parts) not in (2, 3) or not parts[1].isdigit():
        return ""
    gid = parts[1]
    active = parts[2] if len(parts) == 3 else request.args.get("section", "overview")
    if active == "overview":
        active = "starter"
    modules = (
        ("__ai_category__", "🏠 OVERVIEW", ""),
        ("starter", "🏠 Dashboard Overview", "?section=overview"),
        ("server-backups", "🗄️ Server Backups", "/server-backups"),
        ("timezone", "🌐 Bot Time Zone", "?section=timezone"),

        ("__ai_category__", "👥 COMMUNITY & COMMUNICATION", ""),
        ("welcome", "👋 Welcome & Goodbye", "/welcome"),
        ("birthdays", "🎂 Birthday Calendar", "/birthdays"),
        ("feedback", "💬 Anonymous Feedback", "/feedback"),
        ("applications", "📝 Applications", "/applications"),
        ("tickets", "🎟️ Support Tickets", "/tickets"),
        ("quick-support", "🆘 Quick Support", "/quick-support"),
        ("messages", "✉️ Message Editor", "/messages"),

        ("__ai_category__", "🧑‍🤝‍🧑 TEAM & MANAGEMENT", ""),
        ("team-management", "👥 Team Management", "/team-management"),
        ("teamlist", "📋 Team List", "/teamlist"),
        ("absence-management", "📅 Absence Management", "/absence-management"),
        ("commands", "🎛️ Manage Commands", "/commands"),

        ("__ai_category__", "🎭 ROLES & VERIFICATION", ""),
        ("auto-role", "🎭 Auto Roles", "/auto-role"),
        ("auto-nickname", "🏷️ Auto Nickname", "/auto-nickname"),
        ("reaction-roles", "🔁 Reaction Roles", "/reaction-roles"),
        ("roles", "🎖️ Roles & Rewards", "?section=roles#settings-panel"),
        ("verification", "🔐 Member Verification", "/verification"),
        ("verified-accounts", "🎮 Gaming Account Verification", "/verified-accounts"),
        ("invite-tracker", "📨 Invite Tracker (Free)", "?section=general#settings-panel"),

        ("__ai_category__", "⚙️ SERVER & ROLEPLAY", ""),
        ("channels", "📡 Channels & Logs", "?section=channels#settings-panel"),
        ("rp-control", "🎭 RP Start / Stop", "/rp-control"),
        ("ausweis", "🪪 RP ID Card", "/ausweis"),
        ("property-sales", "🏡 Property Sales", "/property-sales"),
        ("temporary-voice", "🔊 Temporary Voice Channels", "/temporary-voice"),
        ("branding", "🎨 Server Branding", "/branding"),
        ("custom-bot", "🤖 Customize Bot Profile", "/custom-bot"),

        ("__ai_category__", "🛡️ SECURITY & MODERATION", ""),
        ("security-lab", "🛡️ Security Center", "/security-lab"),
        ("honeypot", "🍯 Honeypot", "/honeypot"),
        ("ping-protection", "📡 Ping Protection", "/ping-protection"),
        ("actions", "⚔️ Action Center", "/actions"),

        ("__ai_category__", "📈 AUTOMATION & ECONOMY", ""),
        ("automation", "📣 Automations", "/automation"),
        ("economy", "💰 Economy", "/economy"),
        ("server-boost", "🚀 Server Boosts", "/server-boost"),
        ("shift-tracker", "⏱️ Shift Management", "/shifts"),

        ("__ai_category__", "🧠 AI & CREATIVITY", ""),
        ("ai", "🧠 AI Assistant & Knowledge", "/ai"),

        ("__ai_category__", "🎮 GAMING", ""),
        ("games", "🎮 IronWolf Games", "/games"),

        ("__ai_category__", "📊 STATISTICS & SYSTEM", ""),
        ("server-statistics", "📊 Server Statistics", "/server-statistics"),
        ("stats", "📈 Live Statistics", "/stats"),
        ("audit-log", "📜 Audit Log", "/audit-log"),
        ("health", "🩺 System Status", "/health"),
        ("module-manager", "🧩 Module Manager", "?section=modules"),
        ("module-template", "🛠️ Module Templates", "?section=template"),

        ("__ai_category__", "👑 PREMIUM FEATURES", ""),
        ("premium", "✨ Premium Overview", "/premium"),
        ("premium-analytics", "📊 WolfAnalytics", "/wolfanalytics"),
    )
    links = []
    try:
        nav_cfg = _guild_config(int(gid))
        if not guild_has_feature(nav_cfg, "custom_bot"):
            modules = tuple(item for item in modules if item[0] != "custom-bot")
    except Exception:
        modules = tuple(item for item in modules if item[0] != "custom-bot")
    for key, label, target in modules:
        if key == "__ai_category__":
            links.append('<div class="module-nav-group-title">' + html.escape(label) + '</div>')
            continue
        href = "/guild/" + gid + (target if target.startswith("?") else target)
        current = (active == "starter" and key == "starter") or active == key
        links.append(
            '<a class="module-nav-link' + (' is-active' if current else '') +
            '" href="' + href + '"' +
            (' aria-current="page"' if current else '') + '>' +
            html.escape(label) + '</a>'
        )
    return (
        '<aside class="module-nav" aria-label="Server modules">'
        '<div class="module-nav-title">SERVER MODULES</div>' +
        '<div class="module-nav-list">' + ''.join(links) + '</div></aside>'
    )

DASHBOARD_TRANSLATIONS = {
    "en": {
        "Dein Server. Deine Regeln.": "Your server. Your rules.",
        "Verwalte deine IronWolf-Server an einem Ort: Einstellungen, Befehle und Modulvorlagen.": "Manage your IronWolf servers in one place: settings, commands, and module templates.",
        "Erfasste Mitglieder": "Tracked members",
        "Befehle": "Commands",
        "IronWolf einladen": "Invite IronWolf",
        "Hinweis: Die Werte aktualisieren sich beim Neuladen der Seite.": "Note: Values update when you reload the page.",
        "Was du hier machen kannst": "What you can do here",
        "Serverbezogene Einstellungen mit Formularen ändern": "Change server-specific settings using forms",
        "Neue Python-Modulvorlagen erstellen und herunterladen": "Create and download new Python module templates",
        "Deine Server": "Your servers",
        "Wähle einen Server, um seine Einstellungen zu öffnen.": "Choose a server to open its settings.",
        "Keine passenden Server gefunden": "No matching servers found",
        "Prüfe deine Discord-Rechte und ob IronWolf auf dem Server ist.": "Check your Discord permissions and make sure IronWolf is on the server.",
        "Mit Discord anmelden": "Sign in with Discord",
        "Einstellungen, Befehle und Module verwalten": "Manage settings, commands, and modules",
        "Server öffnen": "Open server",
        "Allgemein": "General",
        "Anonymes Feedback": "Anonymous feedback",
        "Befehle im Dashboard öffnen": "Open commands in dashboard",
        "Erneut anmelden": "Sign in again"
    },
    "de": {
        "Your Control Center 🐺": "Dein Kontrollzentrum 🐺",
        "Manage your connected Discord servers from one convenient dashboard.": "Verwalte deine verbundenen Discord-Server bequem über ein Dashboard.",
        "Your servers": "Deine Server",
        "Choose a server to open its settings.": "Wähle einen Server, um seine Einstellungen zu öffnen.",
        "No matching servers found.": "Keine passenden Server gefunden.",
        "Manage settings, commands, and modules": "Einstellungen, Befehle und Module verwalten",
        "Open server": "Server öffnen",
        "General settings": "Allgemeine Einstellungen",
        "Channels & logs": "Kanäle & Protokolle",
        "Roles": "Rollen",
        "Temporary voice channels": "Temporäre Sprachkanäle",
        "Protection & moderation": "Schutz & Moderation",
        "Bot language": "Bot-Sprache",
        "English": "Englisch",
        "Save settings": "Einstellungen speichern",
        "Back to settings": "Zurück zu den Einstellungen",
        "Skip to content": "Zum Inhalt springen",
        "Switch server": "Server wechseln",
        "Server Settings": "Servereinstellungen",
        "Main navigation": "Hauptnavigation",
        "Server modules": "Servermodule",
        "CONTROL CENTER": "KONTROLLZENTRUM",
        "WELCOME TO IRONWOLF": "WILLKOMMEN BEI IRONWOLF",
        "Premium costs €5 per year.": "Premium kostet 5 € pro Jahr.",
        "Join our Discord": "Tritt unserem Discord bei",
        "Manage Premium": "Premium verwalten",
        "Tracked members": "Erfasste Mitglieder",
        "Commands": "Befehle",
        "Invite IronWolf": "IronWolf einladen",
        "Support open": "Support öffnen",
        "Status is retrieved directly from the running bot process.": "Der Status wird direkt aus dem laufenden Bot-Prozess ermittelt.",
        "No matching servers found.": "Keine passenden Server gefunden.",
        "Sign in with Discord": "Mit Discord anmelden",
        "Sign in again": "Erneut anmelden",
        "Open server": "Server öffnen",
        "General settings": "Allgemeine Einstellungen",
        "Channels & logs": "Kanäle & Protokolle",
        "Temporary voice channels": "Temporäre Sprachkanäle",
        "Protection & moderation": "Schutz & Moderation"
    }
}

# The dashboard is English-only. Reuse the existing German catalogue in reverse
# so legacy German labels and messages are rendered in English as well.
DASHBOARD_TRANSLATIONS["en"].update({
    translated: source
    for source, translated in DASHBOARD_TRANSLATIONS["de"].items()
    if translated and translated != source
})
DASHBOARD_TRANSLATIONS["en"].update({
    "🎨 KI & Kreativität": "🎨 AI & Creativity",
    "🤖 AI Assistant & Wissen": "🤖 AI Assistant & Knowledge",
    "🖼️ Bildgenerierung": "🖼️ Image Generation",
    "Gültig bis": "Valid until",
    "Speichern": "Save",
    "Einstellungen": "Settings",
    "Zur Serverübersicht": "Back to server overview",
    "Module suchen …": "Search modules …",
    "Modul suchen …": "Search modules …",
    "Module durchsuchen": "Search modules",
    "Modul-Manager": "Module Manager",
    "Aktionszentrale": "Action Center",
    "Wichtige Hinweise": "Important notes",
    "So funktioniert es": "How it works",
    "Wähle unten den Server aus, den du verwalten möchtest.": "Select the server you want to manage below.",
    "Du brauchst Administrator- oder Server-verwalten-Rechte.": "You need Administrator or Manage Server permissions.",
    "Der Bot muss auf dem Server online sein.": "The bot must be online on the server.",
    "Änderungen an Modulen und Befehlen gelten nur für den ausgewählten Server.": "Changes to modules and commands apply only to the selected server.",
    "Gefährliche Aktionen benötigen zusätzliche Bestätigung und passende Rechte.": "Dangerous actions require additional confirmation and appropriate permissions.",
    "Wähle einen Server, um seine Einstellungen zu öffnen.": "Select a server to open its settings.",
    "Deine Server": "Your servers",
})


# Additional legacy German UI strings. The dashboard is intentionally English-only.
DASHBOARD_TRANSLATIONS["en"].update({
    "Dein Server. Deine Regeln.": "Your server. Your rules.",
    "Verwalte deine IronWolf-Server an einem Ort: Einstellungen, Befehle und Modulvorlagen.": "Manage your IronWolf servers in one place: settings, commands, and module templates.",
    "Die Anmeldung erfolgt über Discord. Du kannst nur Server verwalten, auf denen du „Server verwalten“ oder Administrator-Rechte besitzt und auf denen der Bot online ist.": "Sign in through Discord. You can only manage servers where you have Manage Server or Administrator permissions and the bot is online.",
    "Windows-App: Nach der Installation kann IronWolf beim Windows-Anmelden starten. Die Discord-Anmeldung bleibt weiterhin erforderlich.": "Windows app: After installation, IronWolf can start when you sign in to Windows. Discord sign-in is still required.",
    "Was du hier machen kannst": "What you can do here",
    "Serverbezogene Einstellungen mit Formularen ändern": "Change server settings using forms",
    "Prefix- und Slash-Befehle einzeln aktivieren/deaktivieren": "Enable or disable prefix and slash commands individually",
    "Neue Python-Modulvorlagen erstellen und herunterladen": "Create and download Python module templates",
    "Einmalige Einrichtung nötig": "One-time setup required",
    "Die Liste wird aus den tatsächlich geladenen Bot-Befehlen erstellt.": "This list is generated from the bot commands that are currently loaded.",
    "Hier steuerst du deine verbundenen Discord Servers bequem über eine Oberfläche.": "Manage your connected Discord servers from one convenient interface.",
    "Prüfe deine Discord-Rechte und ob IronWolf auf dem Server ist.": "Check your Discord permissions and make sure IronWolf is on the server.",
    "Es werden keine Discord-ID, kein Name und keine IP-Adresse im Feedback-Datensatz gespeichert. Die Statistik ist zusammengefasst.": "No Discord ID, name, or IP address is stored in feedback records. Statistics are aggregated.",
    "Bitte konfiguriere": "Please configure",
    "Erneut anmelden": "Sign in again",
    "Discord-Anmeldung": "Discord sign-in",
    "Anmeldung fehlgeschlagen": "Sign-in failed",
    "OAuth-Prüfung fehlgeschlagen": "OAuth validation failed",
    "Discord konnte nicht erreicht werden": "Could not reach Discord",
    "Dein Premium-Konto": "Your Premium account",
    "Dein Zugriff wird an dein angemeldetes Discord-Konto gebunden.": "Your access is linked to your signed-in Discord account.",
    "Dein Plan und die enthaltenen Funktionen werden bei jedem Seitenaufruf direkt aus deinem aktuellen Premium-Zugang geladen.": "Your plan and included features are loaded from your current Premium access on every page visit.",
    "Zur Serverübersicht": "Back to server overview",
    "Serverübersicht für Admins": "Admin server overview",
    "Alle Discord-Server, auf denen IronWolf aktuell Mitglied ist.": "All Discord servers IronWolf is currently a member of.",
    "Der Bot ist aktuell mit keinem Server verbunden oder die Serverliste ist noch nicht verfügbar.": "The bot is not currently connected to any servers, or the server list is not available yet.",
    "Premium für mehrere Discord-Konten vergeben": "Grant Premium to multiple Discord accounts",
    "Du kannst mehrere IDs gleichzeitig einfügen – jeweils eine pro Zeile oder getrennt durch Komma oder Leerzeichen.": "You can enter multiple IDs at once, one per line or separated by commas or spaces.",
    "Discord-Benutzer-IDs": "Discord user IDs",
    "Premium für alle IDs freischalten": "Grant Premium to all IDs",
    "Maximal 100 IDs pro Vorgang. Bereits vorhandenes Premium wird um weitere 365 Tage verlängert.": "Maximum 100 IDs per operation. Existing Premium access is extended by another 365 days.",
    "Premium-Benutzer verwalten": "Manage Premium users",
    "Premium-Benutzerverwaltung": "Premium user management",
    "Premium-Zugänge zentral verwalten.": "Manage Premium access centrally.",
    "Nur manuell über das Dashboard vergebene Premium-Zugänge können hier widerrufen werden.": "Only Premium access granted manually through the dashboard can be revoked here.",
    "Geschützt": "Protected",
    "Admin-Premium wurde widerrufen.": "Admin Premium access has been revoked.",
    "Für diese ID wurde keine Admin-Freischaltung gefunden.": "No admin grant was found for this ID.",
    "Du brauchst Administrator- oder Server-verwalten-Rechte.": "You need Administrator or Manage Server permissions.",
    "Die kostenlose 15-Tage-Testphase wurde auf diesem Server bereits verwendet.": "The free 15-day trial has already been used on this server.",
    "Dieser Server ist bereits mit einem anderen Premium-Konto verknüpft.": "This server is already linked to another Premium account.",
    "Premium ist für dieses Discord-Konto nicht freigeschaltet. Bitte wende dich an den Support.": "Premium is not enabled for this Discord account. Please contact support.",
    "Enabled für diesen Server": "Enabled for this server",
    "Konto berechtigt, Server noch nicht verknüpft": "Account eligible; server not linked yet",
    "Nicht im Kontoplan enthalten": "Not included in the account plan",
    "Security-Befehle verwalten": "Manage security commands",
    "Serververwaltung öffnen": "Open server management",
    "Premium für ": "Premium for ",
    "Premium wird aktiviert, wenn dein Konto Premium hat, dein Server manuell freigeschaltet wurde oder du die kostenlose 15-Tage-Testphase hier startest.": "Premium is enabled when your account has Premium, your server has been manually granted access, or you start the free 15-day trial here.",
    "Premium ist auf diesem Server bis einschließlich ": "Premium is active on this server through ",
    "Dieser Server ist mit deinem Premium-Konto verknüpft. Dein Kontoplan wird automatisch angezeigt.": "This server is linked to your Premium account. Your account plan is shown automatically.",
    "Die kostenlose Testphase ist für diesen Server aktiv. Es ist keine weitere Aktion nötig.": "The free trial is active for this server. No further action is required.",
    "Dieser Server ist bereits mit einem anderen Discord-Konto verknüpft. Die Verknüpfung wird nicht automatisch überschrieben.": "This server is already linked to another Discord account. The existing link will not be overwritten automatically.",
    "Dieser Server wurde manuell für Premium freigeschaltet. Alle Premium-Module sind verfügbar.": "This server has been manually granted Premium access. All Premium modules are available.",
    "Mein Premium-Konto mit diesem Server verknüpfen": "Link my Premium account to this server",
    "Alle Premium-Module sind gesperrt, bis du Premium verknüpfst oder die kostenlose Testphase startest. Die 15 Tage beginnen erst nach deinem Klick.": "All Premium modules remain locked until you link Premium or start the free trial. The 15 days begin only after you click.",
    "Die kostenlose 15-Tage-Testphase wurde bereits verwendet und ist abgelaufen. Alle Premium-Module sind gesperrt. Wende dich an den Support für Premium.": "The free 15-day trial has already been used and has expired. All Premium modules are locked. Contact support for Premium.",
    "Nachrichtenplaner": "Message scheduler",
    "Änderung gespeichert": "Changes saved",
    "Bitte einen gültigen Kanal und ein gültiges Intervall auswählen.": "Please select a valid channel and interval.",
    "Bitte einen gültigen Textkanal dieses Servers auswählen.": "Please select a valid text channel on this server.",
    "Die Nachricht muss zwischen 1 und 1800 Zeichen lang sein.": "The message must be between 1 and 1,800 characters.",
    "Geplante Nachrichten sind eine Premium-Funktion. Verknüpfe zuerst dein berechtigtes Konto auf der Premium-Seite.": "Scheduled messages are a Premium feature. First link your eligible account on the Premium page.",
    "Textkanal auswählen": "Select text channel",
    "Letzter Lauf erfolgreich": "Last run successful",
    "Letzter Lauf mit Fehler": "Last run failed",
    "Noch kein Lauf protokolliert": "No run recorded yet",
    "Status unbekannt": "Unknown status",
    "Nächster Lauf:": "Next run:",
    "Fehler:": "Error:",
    "Veröffentliche automatisch wiederkehrende Server-Ankündigungen. Die erste Nachricht wird erst nach dem gewählten Intervall gesendet.": "Automatically publish recurring server announcements. The first message is sent only after the selected interval.",
    "Mindestens 60 Minuten zwischen Nachrichten; maximale Nachrichtenlänge 1800 Zeichen. Erwähnungen werden standardmäßig deaktiviert.": "At least 60 minutes between messages; maximum message length is 1,800 characters. Mentions are disabled by default.",
    "Nachricht": "Message",
    "Vorlagenname (optional)": "Template name (optional)",
    "z. B. Wöchentliche Ankündigung": "e.g. Weekly announcement",
    "Automation speichern": "Save automation",
    "Als Vorlage speichern": "Save as template",
    "Gespeicherte Nachrichtenvorlagen": "Saved message templates",
    "Vorlagen können in die Automation geladen oder dupliziert werden. Beim Laden bleibt die Automation zunächst deaktiviert.": "Templates can be loaded into the automation or duplicated. The automation remains disabled when a template is loaded.",
    "Vorlage laden": "Load template",
    "Duplizieren": "Duplicate",
    "Löschen": "Delete",
    "Ausweis-Einstellungen gespeichert.": "ID card settings saved.",
    "Keine Rolle vergeben": "No role assigned",
    "Teamrolle auswählen": "Select team role",
    "Prüfkanal auswählen": "Select review channel",
    "Kein zusätzlicher Kanal": "No additional channel",
    "Ausstellung": "Issuance",
    "Anträge automatisch genehmigen und Ausweise ausstellen": "Automatically approve requests and issue ID cards",
    "Teamrolle für manuelle Prüfung": "Team role for manual review",
    "Kanal für Ausweisanträge / Teamprüfung": "Channel for ID card requests / team review",
    "Optionaler Kanal für fertige Ausweise": "Optional channel for completed ID cards",
    "Server-Beitrittsdatum anzeigen": "Show server join date",
    "Ausweissystem speichern": "Save ID card system",
    "Der Ausweis ist ein digitaler Server-Ausweis, kein amtlicher Identitätsnachweis. Der Bot benötigt passende Rollen- und Kanalrechte.": "This is a digital server ID card, not an official identity document. The bot needs the appropriate role and channel permissions.",
    "Geburtstagskalender": "Birthday calendar",
    "Geburtstage": "Birthdays",
    "Geburtstag eintragen": "Submit birthday",
    "Geburtstags-Einstellungen": "Birthday settings",
    "Kanal auswählen": "Select channel",
    "Kanal für automatische Geburtstagsgrüße": "Channel for automatic birthday greetings",
    "Noch keine Geburtstage gespeichert. Mitglieder können den Button unten verwenden oder /geburtstag nutzen.": "No birthdays have been saved yet. Members can use the button below or the /birthday command.",
    "Teamliste erstellen": "Create team list",
    "Teamrollen auswählen": "Select team roles",
    "Einstellungen speichern": "Save settings",
    "Teamliste-Einstellungen gespeichert.": "Team list settings saved.",
    "Teamliste wurde in Discord gesendet (": "Team list sent to Discord (",
    "Wähle oben mindestens eine Rolle aus und speichere die Auswahl, um die Vorschau zu sehen.": "Select at least one role above and save your selection to view the preview.",
    "Mitglied(er) mit ausgewählten Rollen gefunden.": "member(s) found with the selected roles.",
    "Ausgewählte Rolle(n)": "Selected role(s)",
    "Kein Mitglied besitzt aktuell eine der ausgewählten Rollen.": "No members currently have any of the selected roles.",
    "Die Mitgliederliste konnte nicht geladen werden. Prüfe, ob der Bot online ist und der privilegierte „Server Members Intent“ im Discord Developer Portal aktiviert ist.": "The member list could not be loaded. Check that the bot is online and the privileged Server Members Intent is enabled in the Discord Developer Portal.",
    "Wähle einen Zielkanal und markiere die Rollen, deren Mitglieder in der Teamliste erscheinen sollen. Du kannst Rollen direkt suchen, ohne Strg oder Cmd gedrückt zu halten.": "Choose a destination channel and select the roles whose members should appear in the team list. You can search for roles directly.",
    "Zielkanal auswählen": "Select destination channel",
    "Kanal für die Teamliste": "Team list channel",
    "Search roles…": "Search roles …",
    "Alle sichtbaren auswählen": "Select all visible",
    "Auswahl leeren": "Clear selection",
    "Zurück zur Teamliste": "Back to team list",
    "Die Verifizierungs-Nachricht wurde in den ausgewählten Kanal gesendet.": "The verification message was sent to the selected channel.",
    "Wähle die Anbieter, den Zielkanal und schreibe die Nachricht direkt hier im Dashboard. Mit „Nachricht jetzt senden“ wird sie sofort in Discord veröffentlicht.": "Choose the providers and destination channel, then write the message here in the dashboard. Select “Send message now” to publish it immediately in Discord.",
    "Zielkanal für die Verifizierungs-Nachricht": "Destination channel for the verification message",
    "Rollen nach erfolgreicher Verifizierung": "Roles granted after successful verification",
    "Einfach die gewünschten Rollen anklicken – mehrere sind möglich.": "Select the roles you want; multiple roles are supported.",
    "Keine auswählbaren Rollen vorhanden.": "No selectable roles are available.",
    "Discord-Nickname nach erfolgreicher Prüfung auf den Gaming-Namen setzen": "Set the Discord nickname to the gaming username after successful verification",
    "Text der Discord-Nachricht": "Discord message text",
    "Maximal 1800 Zeichen; leer lassen für den Standardtext.": "Maximum 1,800 characters; leave blank to use the default text.",
    "Niemals Passwörter oder Login-Codes im Discord-Chat abfragen. Die echten Konto-Anmelde- und Verifizierungsabläufe müssen separat eingerichtet sein.": "Never request passwords or login codes in Discord chat. Actual account sign-in and verification flows must be configured separately.",
    "Steam nutzt Steam OpenID und Roblox benötigt eine konfigurierte OAuth-Anwendung mit exakt passender Redirect-URI in Railway und im Entwicklerportal.": "Steam uses Steam OpenID. Roblox requires an OAuth application with an exactly matching redirect URI in Railway and the developer portal.",
    "Nachricht jetzt senden": "Send message now",
    "Welcome-Kanal": "Welcome channel",
    "Goodbye-Kanal": "Goodbye channel",
    "Öffentlicher Willkommenskanal": "Public welcome channel",
    "Willkommensnachricht": "Welcome message",
    "Auch Bot-Konten begrüßen": "Also welcome bot accounts",
    "Willkommensnachricht zusätzlich privat senden": "Also send the welcome message privately",
    "Private DM-Willkommensnachricht": "Private welcome DM",
    "Abschiedsnachricht": "Goodbye message",
    "Welcome-Einstellungen speichern": "Save welcome settings",
    "Wenn keine Kategorie gewählt wird, übernimmt der neue Raum die Kategorie des Trigger-Kanals. Der Bot benötigt „Kanäle verwalten“, „Kanäle ansehen“, „Verbinden“ und „Mitglieder verschieben“.": "If no category is selected, the new channel inherits the trigger channel's category. The bot needs Manage Channels, View Channels, Connect, and Move Members permissions.",
    "Temporary-Voice-Einstellungen speichern": "Save temporary voice settings",
    "Ungültige Rolle ausgewählt.": "Invalid role selected.",
    "Bitte einen gültigen Textkanal für die Teamliste auswählen.": "Please select a valid text channel for the team list.",
    "Wähle zuerst einen Zielkanal aus und speichere die Einstellungen.": "Select a destination channel and save the settings first.",
    "Wähle mindestens eine Rolle aus, um die Teamliste zu senden.": "Select at least one role before sending the team list.",
    "Aktuell wurden keine Mitglieder mit den ausgewählten Rollen gefunden.": "No members were found with the selected roles.",
    "Teamliste konnte nicht gesendet werden": "Could not send team list",
    "Prüfe, ob der Bot im ausgewählten Kanal Nachrichten senden darf und der Server Members Intent aktiviert ist.": "Check that the bot can send messages in the selected channel and that Server Members Intent is enabled.",
    "Die Teamliste nutzt die aktuellen Discord-Rollen und kann in einen Kanal gesendet werden.": "The team list uses current Discord roles and can be sent to a channel.",
    "Konto wurde gespeichert": "Account saved",
    "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.": "Security check failed. Please reload the page.",
    "Ungültiger Kanal oder ungültige Kategorie ausgewählt.": "Invalid channel or category selected.",
    "Ungültige Kategorie ausgewählt.": "Invalid category selected.",
    "Ungültigen Sprachkanal ausgewählt.": "Invalid voice channel selected.",
    "Ungültige Level-Rolle für Level": "Invalid level role for level",
    "Die minimale XP-Zahl darf nicht größer als die maximale XP-Zahl sein.": "The minimum XP value cannot be greater than the maximum XP value.",
    "Bitte einen gültigen Invite-Tracker-Logkanal auswählen.": "Please select a valid invite tracker log channel.",
    "Es können maximal 100 gesperrte Domains gespeichert werden.": "You can save a maximum of 100 blocked domains.",
    "Speichern fehlgeschlagen": "Save failed",
    "Änderungen konnten nicht gespeichert werden": "Changes could not be saved",
    "Die Einstellungen wurden zurückgesetzt. Prüfe die Railway-Logs nach": "The settings were rolled back. Check the Railway logs for",
    "Wähle optional eine Rolle für Level 1 bis 50. Beim Erreichen des Levels versucht IronWolf, die passende Rolle zu vergeben. Die Bot-Rolle muss darüber liegen.": "Optionally choose a role for levels 1 through 50. IronWolf will try to assign the matching role when a member reaches that level. The bot role must be higher.",
    "Belohnungsrolle für Level": "Reward role for level",
    "Discord-Rolle erstellt. Du kannst sie jetzt im Nachrichten-Editor für einen Rollen-Button auswählen.": "Discord role created. You can now select it for a role button in the message editor.",
    "Wähle den Sprachkanal, über den Nutzer temporäre Räume erstellen, und die Zielkategorie.": "Choose the voice channel members use to create temporary rooms and the destination category.",
    "Invite-Tracker aktivieren (Premium erforderlich)": "Enable Invite Tracker (Free)",
    "Log-, Level-Up-, Ticket-, Vorschlags- und Verifizierungskanäle": "Log, level-up, ticket, suggestion, and verification channels",
    "Trigger und Zielkategorie für temporäre Räume": "Trigger and destination category for temporary channels",
    "Befehle & Slash-Commands ansehen": "View commands and slash commands",
    "Bot ist gerade nicht bereit": "The bot is not ready right now",
    "Einstellungen wurden gespeichert": "Settings saved",
    "Nachricht konnte nicht gesendet werden": "Could not send message",
    "Der ausgewählte Kanal ist nicht verfügbar.": "The selected channel is unavailable.",
    "Wähle den Gaming-Anbieter aus, dessen Konto du verknüpfen möchtest:": "Choose the gaming provider whose account you want to link:",
    "Kanal für automatische Geburtstagsgrüße auswählen": "Select a channel for automatic birthday greetings",
    "Teamliste": "Team list",
    "Ausgewählte Rolle": "Selected role",
    "Server-Einstellungen": "Server settings",
    "Servermodule": "Server modules",
    "Übersicht": "Overview",
    "Allgemeine Einstellungen": "General settings",
    "Kanäle & Logs": "Channels & Logs",
    "Rollen & Berechtigungen": "Roles & Permissions",
    "Schutz & Moderation": "Protection & Moderation",
    "Temporäre Sprachkanäle": "Temporary Voice Channels",
    "Anonymes Feedback": "Anonymous feedback",
    "Teamliste": "Team list",
    "Geburtstagskalender": "Birthday calendar",
    "Premium verwalten": "Manage Premium",
    "Support öffnen": "Open support",
    "Bot verbunden": "Bot connected",
    "BOT VERBUNDEN": "BOT CONNECTED",
    "Erfasste Mitglieder": "Tracked members",
    "Befehle": "Commands",
    "Einstellungen": "Settings",
    "Speichern": "Save",
    "Zur Serverübersicht": "Back to server overview",
    "Bitte warte kurz und lade die Seite erneut.": "Please wait a moment and reload the page.",
    "Discord ist momentan nicht erreichbar. Bitte versuche es später erneut.": "Discord is currently unavailable. Please try again later.",
    "Bitte versuche es später erneut.": "Please try again later.",
    "Bitte versuche die Anmeldung erneut.": "Please try signing in again.",
    "Die Anmeldung konnte nicht bestätigt werden.": "Sign-in could not be verified.",
    "Die Nachricht darf höchstens 1800 Zeichen lang sein.": "The message can be no longer than 1,800 characters.",
    "Bitte wähle einen gültigen Textkanal.": "Please select a valid text channel.",
    "Bitte wähle nur gültige Rollen aus.": "Please select only valid roles.",
    "Du brauchst Administrator- oder Server-verwalten-Rechte.": "You need Administrator or Manage Server permissions.",
    "Bitte eine gültige Geburtstagsrolle auswählen.": "Please select a valid birthday role.",
    "Bitte einen gültigen Textkanal für Geburtstagsgrüße auswählen.": "Please select a valid text channel for birthday greetings.",
    "Bitte einen gültigen Textkanal für den Eintragen-Button auswählen.": "Please select a valid text channel for the signup button.",
    "Einstellungen gespeichert.": "Settings saved.",
    "Änderungen gespeichert.": "Changes saved.",
    "Temporärer Voice-Trigger": "Temporary voice trigger",
    "Cursor-Größe": "Cursor size",
    "0 selected": "0 selected",
    "Gelöschte Rolle": "Deleted role",
    "Gelöschter Kanal": "Deleted channel",
    "Nicht verfügbar": "Unavailable",
    "Nicht ausgewählt": "Not selected",
    "Prüfrolle": "Review role",
    "Aktivitätsverlauf": "Activity history",
    "Der Bot benötigt „Rollen verwalten“ und seine höchste Rolle muss über der ausgewählten Rolle liegen.": "The bot needs Manage Roles, and its highest role must be above the selected role.",
    "Das Steam-Konto ist gespeichert. Im Dashboard ist für diesen Server noch keine Verifizierungsrolle ausgewählt.": "The Steam account is saved. No verification role has been selected for this server in the dashboard yet.",
    "Klicke auf **Ausweis beantragen**. Das Formular wird dir privat per DM geschickt. Dein fertiger Ausweis wird als Bild im ausgewählten Kanal und zusätzlich per DM veröffentlicht.": "Click **Apply for ID card**. The form will be sent to you privately by DM. Your completed ID card will be published as an image in the selected channel and sent by DM as well.",
    "Turns on the link checks selected below.": "Enables the link checks selected below.",
    "Removes discord.gg and discord.com/invite links, except for allowed roles or channels.": "Removes discord.gg and discord.com/invite links except for allowed roles or channels.",
    "Removes link messages sent by webhooks. Normal webhook messages without links remain allowed.": "Removes link messages sent by webhooks. Normal webhook messages without links remain allowed.",
    "Blocks listed domains and known Discord/Steam impersonation patterns.": "Blocks blocked domains and known Discord/Steam impersonation patterns.",
    "Roles allowed to post Discord invites": "Roles allowed to send Discord invites",
    "Only these roles bypass the invite filter, not scam or webhook protection.": "Only these roles bypass the invite filter, not scam or webhook protection.",
    "Channels where Discord invites are allowed": "Channels where Discord invites are allowed",
    "Only these channels bypass the invite filter.": "Only these channels bypass the invite filter.",
    "One domain per line, e.g. fake-login.example. Maximum 100 domains.": "One domain per line, e.g. fake-login.example. Maximum 100 domains.",
    "Die Ausnahmelisten gelten ausschließlich für Discord-Invite-Links. Scam-Erkennungen und verdächtige Links aus Webhooks werden weiterhin blockiert. Für die automatische Löschung benötigt IronWolf „Nachrichten verwalten“ im jeweiligen Kanal.": "The allowlists apply only to Discord invite links. Scam detections and suspicious webhook links are still blocked. IronWolf needs Manage Messages in the relevant channel to delete messages automatically.",
    "Detects an unusual number of new members within a time window.": "Detects an unusually high number of new members within a time window.",
    "Join threshold": "Joins before alert",
    "Detection window (seconds)": "Detection window (seconds)",
    "Protection period (seconds)": "Lockdown duration (seconds)",
    "Timeout duration (minutes)": "Timeout duration (minutes)",
    "Account age signal (days)": "Account age threshold (days)",
    "Action during protection period": "Action during lockdown",
    "Safety note: Account age is context only and does not trigger a punishment by itself. In Timeout mode, non-bot members who join during an active protection period are timed out for the configured duration. Requires Moderate Members and a suitable bot role position.": "Security note: Account age is contextual information only and does not trigger a penalty by itself. In Timeout mode, non-bot members who join during an active lockdown are restricted for the configured duration. Requires Moderate Members and an appropriate role position.",
    "How the protection period works": "How the lockdown works",
    "IronWolf counts non-bot joins during the configured detection window.": "IronWolf counts non-bot joins during the configured time window.",
    "When the threshold is reached, a protection period starts and a security log is sent.": "When the threshold is reached, a lockdown is activated and a security log is sent.",
    "During the protection period, the bot logs joins and applies the selected action to new members.": "During the lockdown, the bot logs joins and either takes no moderation action or applies a timeout, depending on the selected action.",
    "Serveraktivität im Überblick: Beitritte, Austritte und Nachrichten. Es werden nur Zähler und Zeitstempel gespeichert – keine Nachrichteninhalte.": "An overview of server activity: joins, leaves, and messages. Only counts and timestamps are stored — never message content.",
    "Letzte 24 Stunden": "Last 24 hours",
    "Letzte 7 Tage": "Last 7 days",
    "Letzte 30 Tage": "Last 30 days",
    "24 Stunden": "24 hours",
    "7 Tage": "7 days",
    "30 Tage": "30 days",
    "Säulendiagramm": "Column chart",
    "Balkendiagramm": "Bar chart",
    "Liniendiagramm": "Line chart",
    "Noch kein Berichtskanal ausgewählt": "No report channel selected yet",
    "Die Erfassung beginnt mit dem Aktivieren von WolfAnalytics. Frühere Aktivitäten werden nicht rückwirkend gezählt.": "Tracking begins when WolfAnalytics is enabled. Earlier activity is not counted retroactively.",
    "Wähle den Berichtskanal unter": "Choose the report channel under",
    "Der Bot kann dort einen Statistikbericht als Bild posten.": "The bot can post a statistics report there as an image.",
})

# Additional local translations for older dashboard pages and server responses.
    "Standard-Cursor": "Standard Cursor",
    "Erstelle ein neues Verifizierungs-Panel oder bearbeite das gespeicherte Panel. Beim Speichern wird die vorhandene Nachricht nach Möglichkeit aktualisiert.": "Create a new verification panel or edit the saved panel. When saved, the existing message is updated whenever possible.",
    "Verifizierungskanal": "Verification Channel",
    "Rolle nach Verifizierung vergeben": "Role to Assign After Verification",
    "Verifizierung speichern und veröffentlichen": "Save and Publish Verification",
    "Verifizierungsnachricht wirklich löschen?": "Are you sure you want to delete the verification message?",
    "Ankündigungskanal": "Announcement Channel",
    "Platzhalter: {mention} für das Mitglied und {server} für den Servernamen.": "Placeholders: {mention} for the member and {server} for the server name.",
    "Quick Support ist ein eigenständiger Support-Kanal und unabhängig vom Ticket-Modul. Mitglieder schreiben direkt in den ausgewählten Kanal; die ausgewählte Support-Rolle wird benachrichtigt.": "Quick Support is a standalone support channel and is independent of the ticket module. Members write directly in the selected channel, and the selected support role is notified.",
    "Eigenständigen Support-Kanal konfigurieren": "Configure Standalone Support Channel",
    "Wenn ein Mitglied im ausgewählten Kanal schreibt, wird die Support-Rolle höchstens einmal alle fünf Minuten pro Mitglied benachrichtigt. Ticket-Panels und Ticket-Einstellungen werden dafür nicht verwendet.": "When a member writes in the selected channel, the support role is notified no more than once every five minutes per member. Ticket panels and ticket settings are not used.",
    "Dieses Wissen gilt nur für diesen Discord-Server. Der KI-Assistent antwortet ausschließlich im ausgewählten öffentlichen Textkanal. Ticket-KI ist nicht verfügbar.": "This knowledge applies only to this Discord server. The AI assistant replies only in the selected public text channel. Ticket AI is not available.",
    "KI-Assistent für diesen Server aktivieren": "Enable AI Assistant for This Server",
    "Der KI-Assistent antwortet ausschließlich im ausgewählten Textkanal. KI in Tickets ist deaktiviert; Bildgenerierung findest du als eigenes Modul unter „AI & Creation“.": "The AI assistant replies only in the selected text channel. AI in tickets is disabled; image generation is available as a separate module under AI & Creation.",
    "KI-Kanal (für Kanal-Modus)": "AI Channel (Channel Mode)",
    "Wähle genau einen Textkanal. Außerhalb dieses Kanals antwortet der KI-Assistent nicht.": "Select exactly one text channel. The AI assistant will not reply outside this channel.",
    "Zusätzliche KI-Anweisungen": "Additional AI Instructions",
    "Serverwissen / Regel / häufige Lösung": "Server Knowledge / Rule / Common Solution",
    "Beispiel: Für die Whitelist muss zuerst ...": "Example: To apply for the whitelist, first…",
    "Eintrag löschen": "Delete Entry",
    "Noch keine Einträge vorhanden.": "No entries available yet.",
    "Zu Favoriten hinzufügen": "Add to Favorites",
    "Favorit umschalten": "Toggle Favorite",
    "Ausgewählt:": "Selected:",
    "Kein Emoji": "No Emoji",
    "Emoji-Auswahl öffnen": "Open Emoji Picker",
    "Stern drücken, um ein Emoji zu favorisieren.": "Click the star to add an emoji to your favorites.",
    "TICKET-ANALYTICS": "TICKET ANALYTICS",
    "Ticket-Übersicht": "Ticket Overview",
    "Übernommen": "Claimed",
    "Hohe Priorität": "High Priority",
    "Die Historie beginnt mit den neuen Bot-Versionen; ältere Schließungen werden nicht rückwirkend ergänzt.": "History starts with the newer bot versions; older closures are not added retroactively.",
    "Free vs. Premium Ticket-System": "Free vs. Premium Ticket System",
    "Normal:": "Standard:",
    "Tickets eröffnen, private Ticket-Kanäle, Support role, Claim/Freigeben und Schließen sowie bis zu zwei Anfrage-Buttons pro Panel. Ein Transcript wird in den Logkanal hochgeladen, wenn er eingerichtet ist.": "Create tickets, use private ticket channels and a support role, claim/release and close tickets, and add up to two request buttons per panel. A transcript is uploaded to the log channel when configured.",
    "Premium Ticket-System:": "Premium Ticket System:",
    "mehrere konfigurierbare Ticket-Panels, bis zu zehn Anfrage-Buttons oder ein Dropdown-Menü mit bis zu zehn Anfragearten pro Panel, One-Button-Modus mit einem „Open Ticket“-Button und privatem Kategorie-Dropdown, eigenes Panel-Branding (Farbe und Logo), Prioritätsmarkierung für wichtige Tickets und Transcript zusätzlich per DM an den Ticket-Ersteller. Premium-Funktionen benötigen einen verknüpften Premium-Plan oder eine aktive Testphase.": "Multiple configurable ticket panels, up to ten request buttons or a dropdown with up to ten request types per panel, a one-button mode with an Open Ticket button and private category dropdown, custom panel branding (color and logo), priority markers for important tickets, and transcripts sent by DM to the ticket creator. Premium features require a linked Premium plan or an active trial.",
    "Erstellt und veröffentlicht ein neues Ticket-Panel direkt aus dem Dashboard.": "Create and publish a new ticket panel directly from the dashboard.",
    "Wähle unten die passende Anfrage aus.": "Choose the appropriate request below.",
    "Emoji für Anfrage 1": "Emoji for Request 1",
    "Button ": "Button ",
    "(optional)": "(Optional)",
    "(Premium)": "(Premium)",
    "Kurze Erklärung für diese Anfrageart": "Short explanation for this request type",
    "Bis zu zwei Buttons sind im Free-Plan enthalten. Dropdowns sind Premium.": "The Free plan includes up to two buttons. Dropdowns are a Premium feature.",
    "Darstellung (Premium)": "Display Mode (Premium)",
    "Buttons (bis zu 10)": "Buttons (up to 10)",
    "Dropdown-Menü (bis zu 10 Optionen)": "Dropdown Menu (up to 10 options)",
    "One Button – Open Ticket + privates Kategorie-Dropdown": "One Button – Open Ticket + Private Category Dropdown",
    "Im Free-Plan sind bis zu zwei Anfrage-Buttons pro Panel verfügbar. Premium kann bis zu zehn Anfragearten als Buttons oder über ein Dropdown anbieten. Im One-Button-Modus erscheint nur „Open Ticket“; das Kategorie-Dropdown wird dem Nutzer anschließend privat angezeigt.": "The Free plan includes up to two request buttons per panel. Premium supports up to ten request types as buttons or in a dropdown. In One Button mode, only Open Ticket is displayed; the category dropdown is then shown privately to the user.",
    "Keine Prioritätsrolle": "No Priority Role",
    "Ticket-Panel erstellen und veröffentlichen": "Create and Publish Ticket Panel",
    "Bestehende Ticket-Panels": "Existing Ticket Panels",
    "Jedes Panel lässt sich einzeln öffnen und bearbeiten.": "Each panel can be opened and edited individually.",
    "Premium-Prioritätsrolle (wird im Ticket erwähnt und erhält Zugriff)": "Premium Priority Role (Mentioned in the Ticket and Granted Access)",
    "Logo vom Computer hochladen (PNG, JPG, GIF, WEBP; max. 5 MB)": "Upload Logo from Computer (PNG, JPG, GIF, WEBP; max. 5 MB)",
    "Aktuelles Logo: ": "Current Logo: ",
    "hochgeladen": "uploaded",
    "Noch kein hochgeladenes Logo.": "No logo uploaded yet.",
    "Alternativ Logo-URL (HTTPS, optional)": "Alternative Logo URL (HTTPS, Optional)",
    "Hochgeladenes Logo entfernen": "Remove Uploaded Logo",
    "Custom Branding ist gesperrt. Verknüpfe Premium mit diesem Server, um Farbe und Logo bearbeiten zu können.": "Custom branding is locked. Link Premium to this server to edit the color and logo.",
    "Panel speichern und veröffentlichen": "Save and Publish Panel",
    "Dieses Ticket-Panel und seine Nachricht wirklich löschen?": "Are you sure you want to delete this ticket panel and its message?",
    "Zurück": "Back",
    "Discord-Berechtigungen fehlen": "Missing Discord Permissions",
    "Gib dem Bot im ausgewählten Panel-Kanal diese Berechtigungen: ": "Give the bot these permissions in the selected panel channel: ",
    "Panel konnte nicht veröffentlicht werden": "Could Not Publish Panel",
    "Zurück zu Bewerbungen": "Back to Applications",
    "IRONWOLF · BEWERBUNGEN": "IRONWOLF · APPLICATIONS",
    "Bewerbungen verwalten": "Manage Applications",
    "Erstelle unbegrenzt viele getrennte Bewerbungs-Panels mit eigenen Fragen und Kanälen.": "Create unlimited separate application panels with their own questions and channels.",
    "Enablede Panels: ": "Enabled Panels: ",
    "Weitere Bewerbung hinzufügen": "Add Another Application",
    "Weitere Bewerbungs-Panels sind nur mit Premium verfügbar.": "Additional application panels are available only with Premium.",
    "KI-gestützte Bewerbungsanalyse": "AI-Assisted Application Analysis",
    "Schätzt bei neuen Bewerbungen, wie stark der Schreibstil Merkmale aufweist, die manchmal mit KI-Unterstützung verbunden sind. Es ist kein zuverlässiger KI-Detektor.": "Estimates whether new applications contain writing-style traits sometimes associated with AI assistance. It is not a reliable AI detector.",
    "KI-Schätzung aktivieren (Premium)": "Enable AI Estimate (Premium)",
    "Premium-Funktion · Mit Premium kannst du die KI-gestützte Bewerbungsanalyse hier aktivieren.": "Premium Feature · With Premium, you can enable AI-assisted application analysis here.",
    "Die Schätzung kann falsch sein und beweist nicht, ob KI verwendet wurde. Sie darf niemals allein über Annahme oder Ablehnung entscheiden.": "The estimate can be wrong and does not prove whether AI was used. It must never be the sole basis for accepting or rejecting an application.",
    "Panel gestalten": "Design Panel",
    "Interner Panel-Name": "Internal Panel Name",
    "Bewerbung": "Application",
    "Bewerben": "Apply",
    "Du möchtest dich bewerben? Klicke auf den Button. Die Fragen werden dir in mehreren Schritten angezeigt.": "Would you like to apply? Click the button. The questions will be shown to you in several steps.",
    "Bewerbungsfragen (eine pro Zeile · Free: max. 10 · Premium: unbegrenzt)": "Application Questions (One per Line · Free: max. 10 · Premium: Unlimited)",
    "Discord-Kanäle": "Discord Channels",
    "Öffentlicher Panel-Kanal": "Public Panel Channel",
    "Privater Bewerbungs-Prüfkanal": "Private Application Review Channel",
    "Protokoll-Kanal": "Log Channel",
    "Rolle, die Bewerbungen bearbeiten darf (optional)": "Role Allowed to Review Applications (Optional)",
    "Rolle bei neuen Bewerbungen anpingen (optional)": "Role to Mention for New Applications (Optional)",
    "Mit Administrator- oder Server-verwalten-Rechten kann man Bewerbungen ebenfalls bearbeiten.": "Users with Administrator or Manage Server permissions can also review applications.",
    "Speichern und Bewerbungs-Panel veröffentlichen": "Save and Publish Application Panel",
    "Namen veröffentlichter Bewerbungs-Buttons ändern": "Edit Published Application Button Labels",
    "Ändere den Text direkt auf dem bereits veröffentlichten Discord-Panel – du musst kein neues Panel erstellen.": "Change the text directly on the published Discord panel; you do not need to create a new panel.",
    "Prefix Commands": "Prefix Commands",
    "Hier kannst du ausschließlich !- und .-Befehle verwalten. Slash-Befehle (/) bleiben immer aktiv.": "You can manage only ! and . prefix commands here. Slash commands (/) always remain active.",
    "Ausgewählte einschalten": "Enable Selected",
    "Ausgewählte ausschalten": "Disable Selected",
    "Nachricht senden": "Send Message",
    "Sendet eine Nachricht ohne automatische @everyone- oder Rollen-Erwähnungen.": "Sends a message without automatic @everyone or role mentions.",
    "Mitglieder moderieren": "Moderate Members",
    "Mitglieder-ID verwenden. Kick und Ban verlangen eine zusätzliche Bestätigung.": "Use a member ID. Kick and Ban require additional confirmation.",
    "Mitglieder-ID für Timeout": "Member ID for Timeout",
    "Mitglieder-ID für Kick": "Member ID for Kick",
    "Zur Bestätigung KICK eingeben": "Type KICK to Confirm",
    "Mitglieder-ID für Ban": "Member ID for Ban",
    "Zur Bestätigung BAN eingeben": "Type BAN to Confirm",
    "Nachrichten löschen": "Delete Messages",
    "Unwiderruflich; es können 1–100 aktuelle Nachrichten entfernt werden.": "Permanent; you can delete 1–100 recent messages.",
    "Zur Bestätigung LOESCHEN eingeben": "Type DELETE to Confirm",
    "Direkte Discord-Aktionen. Berechtigungen werden beim Absenden erneut geprüft.": "Direct Discord actions. Permissions are checked again when submitted.",
    "Prüfen": "Check",
    "Live-Prüfung der wichtigsten IronWolf-Einstellungen und Bot-Rechte. ": "Live check of the most important IronWolf settings and bot permissions. ",
    "Empfohlene nächste Schritte": "Recommended Next Steps",
    "Aktiviere Premium für diesen Server, um Statistiken, Diagramme und Discord-Berichte freizuschalten.": "Enable Premium for this server to unlock statistics, charts, and Discord reports.",
    "Säulendiagramm": "Column Chart",
    "Balkendiagramm": "Bar Chart",
    "Liniendiagramm": "Line Chart",
    "Serveraktivität im Überblick: Beitritte, Austritte und Nachrichten. Es werden nur Zähler und Zeitstempel gespeichert – keine Nachrichteninhalte.": "An overview of server activity: joins, leaves, and messages. Only counts and timestamps are stored — never message content.",
    "Hinweis: Die Erfassung beginnt mit dem Aktivieren von WolfAnalytics. Frühere Aktivitäten werden nicht rückwirkend gezählt.": "Note: Tracking starts when WolfAnalytics is enabled. Earlier activity is not counted retroactively.",
    "Wähle den Berichtskanal unter ": "Choose the report channel under ",
    "Servereinstellungen → Kanäle": "Server Settings → Channels",
    "Der Bot kann dort einen Statistikbericht als Bild posten.": "The bot can post a statistics report there as an image.",

    "Discord Serverss": "Discord servers",
    "Kauf-Tickets werden privat für Käufer und Staff erstellt. Staff kann Zahlungen eintragen; erst bei vollständiger Zahlung kann ein Anwesen als verkauft markiert werden.": "Purchase tickets are created privately for buyers and staff. Staff can record payments; a property can be marked as sold only after full payment.",
    "Gestalte die Nachricht, wähle den Zielkanal und entscheide, welche Team-Aktionsbuttons erscheinen.": "Design the message, choose the destination channel, and decide which team action buttons should appear.",
    "In Discord erscheint ein einzelner Button „Open Team Management“. Alle Auswahlen und Aktionen laufen anschließend privat direkt in Discord. Rollen, Rangfolge und Team-Ban-Rolle konfigurierst du unter Team Settings.": "Discord displays a single Open Team Management button. All selections and actions then take place privately in Discord. Configure roles, hierarchy, and the team ban role under Team Settings.",
    "Teamliste konnte nicht gesendet werden": "Could not Send Team List",
    "Prüfe, ob der Bot im ausgewählten Kanal Nachrichten senden darf und der Server Members Intent aktiviert ist.": "Check that the bot can send messages in the selected channel and that the Server Members Intent is enabled.",
    "Zurück zur Teamliste": "Back to Team List",
    "Teamliste erstellen": "Create Team List",
    "Wähle einen Zielkanal und markiere die Rollen, deren Mitglieder in der Teamliste erscheinen sollen. Du kannst Rollen direkt suchen, ohne Strg oder Cmd gedrückt zu halten.": "Choose a destination channel and select the roles whose members should appear in the team list. You can search for roles directly without holding Ctrl or Cmd.",
    "Zielkanal auswählen": "Select Destination Channel",
    "Teamrollen auswählen": "Select Team Roles",
    "Teamrollen durchsuchen": "Search Team Roles",
    "Alle sichtbaren auswählen": "Select All Visible",
    "Auswahl leeren": "Clear Selection",
    "Mitglied(er) mit ausgewählten Rollen gefunden.": "member(s) found with the selected roles.",
    "Aus Gründen der Ladezeit werden maximal 1.000 Einträge angezeigt.": "A maximum of 1,000 entries are shown to keep loading times low.",
    "Kein Mitglied besitzt aktuell eine der ausgewählten Rollen.": "No members currently have any of the selected roles.",
    "IRONWOLF · TEAMLISTE": "IRONWOLF · TEAM LIST",
    "Die Teamliste nutzt die aktuellen Discord-Rollen und zeigt Online-, Abwesend-, Bitte-nicht-stören- und Offline-Status. Die Seite aktualisiert sich automatisch alle 2 Minuten.": "The team list uses current Discord roles and displays Online, Away, Do Not Disturb, and Offline statuses. The page refreshes automatically every two minutes.",
    "Übersicht": "Overview",
    "Teamliste": "Team List",
    "Wähle die Anbieter, den Zielkanal und schreibe die Nachricht direkt hier im Dashboard. Mit „Nachricht jetzt senden“ wird sie sofort in Discord veröffentlicht.": "Choose the providers and destination channel, then write the message directly in the dashboard. Select Send Message Now to publish it immediately in Discord.",
    "Zielkanal für die Verifizierungs-Nachricht": "Destination Channel for the Verification Message",
    "Rollen nach erfolgreicher Verifizierung": "Roles to Assign After Successful Verification",
    "Einfach die gewünschten Rollen anklicken – mehrere sind möglich.": "Simply click the roles you want; you can select multiple roles.",
    "Keine auswählbaren Rollen vorhanden.": "No selectable roles are available.",
    "Discord-Nickname nach erfolgreicher Prüfung auf den Gaming-Namen setzen": "Set the Discord Nickname to the Gaming Name After Successful Verification",
    "Text der Discord-Nachricht": "Discord Message Text",
    "Maximal 1800 Zeichen; leer lassen für den Standardtext.": "Maximum 1,800 characters; leave blank to use the default text.",
    "Niemals Passwörter oder Login-Codes im Discord-Chat abfragen. Die echten Konto-Anmelde- und Verifizierungsabläufe müssen separat eingerichtet sein.": "Never ask for passwords or login codes in Discord chat. Actual account sign-in and verification flows must be configured separately.",
    "Steam nutzt Steam OpenID und Roblox benötigt eine konfigurierte OAuth-Anwendung mit exakt passender Redirect-URI in Railway und im Entwicklerportal.": "Steam uses Steam OpenID, while Roblox requires a configured OAuth application with an exact matching redirect URI in Railway and the developer portal.",
    "Öffentlicher Willkommenskanal": "Public Welcome Channel",
    "Hinweis: Der Bot benötigt im gewählten Kanal die Berechtigung „Kanal ansehen“ und „Nachrichten senden“.": "Note: The bot needs View Channel and Send Messages permissions in the selected channel.",
    "Lege fest, welche Fragen Mitglieder beim Antrag beantworten. Die jeweilige Überschrift erscheint später direkt als Feldtitel auf dem Ausweisbild. Wähle getrennt den Kanal für das Antrags-Panel und den Kanal, in dem fertige Ausweisbilder veröffentlicht werden. Beim Speichern wird das Panel im Panel-Kanal erstellt oder aktualisiert.": "Choose which questions members must answer when applying. Each heading appears as a field label on the ID card image. Select the application panel channel and the channel where completed ID card images will be published separately. Saving creates or updates the panel in the selected channel.",
    "Wenn keine Kategorie gewählt wird, übernimmt der neue Raum die Kategorie des Trigger-Kanals. Der Bot benötigt „Kanäle verwalten“, „Kanäle ansehen“, „Verbinden“ und „Mitglieder verschieben“.": "If no category is selected, the new room inherits the trigger channel's category. The bot needs Manage Channels, View Channels, Connect, and Move Members permissions.",
    "Speichern fehlgeschlagen": "Save Failed",
    "Lege fest, in welcher Zeitzone der Bot Zeiten für diesen Server anzeigen und verwenden soll. Diese Einstellung betrifft nur die Bot-Konfiguration.": "Choose the time zone the bot should use to display and process times for this server. This setting affects only the bot configuration.",
    "Wähle den Sprachkanal, über den Nutzer temporäre Räume erstellen, und die Zielkategorie.": "Choose the voice channel members use to create temporary rooms and the destination category.",
    "Du bearbeitest ausschließlich dieses Schutzmodul. AutoMod, Anti-Spam und Anti-Flood sind hier zu einem gemeinsamen Modul zusammengefasst.": "You are editing only this protection module. AutoMod, Anti-Spam, and Anti-Flood are combined into one module here.",
    "Ein gemeinsames Schutzmodul: AutoMod, Anti-Spam und Anti-Flood arbeiten zusammen und werden über einen einzigen Schalter gesteuert.": "A unified protection module: AutoMod, Anti-Spam, and Anti-Flood work together and are controlled by a single toggle.",
    "Scam-Links und verdächtige Domains erkennen": "Detect Scam Links and Suspicious Domains",
    "Log-Kanal für diese Kategorie": "Log Channel for This Category",
    "Öffne eine Kategorie, um sie einzeln ein- oder auszuschalten. Ausgeschaltete Kategorien erzeugen keine Einträge. Ticket-Nachrichten werden aus Datenschutzgründen nicht mitgeloggt.": "Open a category to enable or disable it individually. Disabled categories do not create log entries. Ticket messages are not logged for privacy reasons.",
    "Füge den Discord-Webhook ein, den du beim Kauf des Notruf-Hamburg-Pakets erhalten hast, und wähle den zugehörigen Zielkanal. Discord-Webhooks sind fest an einen Kanal gebunden; der ausgewählte Kanal muss deshalb zum Webhook passen.": "Paste the Discord webhook you received when purchasing the Notruf Hamburg package and select its destination channel. Discord webhooks are bound to a specific channel, so the selected channel must match the webhook.",
    "Die Webhook-URL wird vertraulich gespeichert und auf der Website nicht wieder angezeigt. Der Test prüft die Verbindung und sendet eine Testnachricht.": "The webhook URL is stored securely and is not shown again on the website. The test checks the connection and sends a test message.",
    "z. B. Gaming, Ankündigungen oder Verifiziert": "e.g. Gaming, Announcements, or Verified",
    "Was wurde zuletzt gemacht?": "Recent Activity",
    "Die letzten Änderungen an den Einstellungen dieses Discord-Servers.": "The latest changes to this Discord server's settings.",
    "Hier erscheinen Änderungen, sobald Einstellungen über das Dashboard gespeichert werden.": "Changes will appear here as soon as settings are saved through the dashboard.",
    "Alle Änderungen ansehen →": "View All Changes →",
    "Änderungsprotokoll öffnen →": "Open Change Log →",
    "Wähle ein Schutzmodul aus, um dessen Einstellungen direkt zu öffnen.": "Select a protection module to open its settings directly.",
    "Honeypot-Schutz": "Honeypot Protection",
    "Wie bei Honeypot-Bots dient dieser Lockkanal als Falle: Normale Mitglieder sollen dort nicht schreiben. Wenn jemand es trotzdem tut, führt IronWolf die gewählte Aktion aus. Stelle sicher, dass der Kanal für normale Mitglieder verborgen ist und nur der Bot ihn lesen kann.": "Like other honeypot bots, this locked channel acts as a trap: regular members should not be able to write there. If someone does, IronWolf performs the selected action. Make sure the channel is hidden from regular members and only the bot can read it.",
    "Nachricht für den Honeypot-Kanal": "Message for the Honeypot Channel",
    "Diese Ausnahmen gelten nur für Honeypot. Suche nach Namen und hake die gewünschten Einträge an.": "These exceptions apply only to the honeypot. Search by name and select the entries you want.",
    "Deine Nachricht": "Your Message",
    "Schreibe hier die Nachricht, die im ausgewählten Kanal erscheinen soll …": "Write the message you want to appear in the selected channel…",
    "Maximal 2000 Zeichen. Die Nachricht wird vom Bot gesendet.": "Maximum 2,000 characters. The message will be sent by the bot.",
    "Auf diesem Server sind keine benutzerdefinierten Emojis verfügbar. Du kannst stattdessen ein normales Emoji eingeben.": "No custom emojis are available on this server. You can enter a standard emoji instead.",
    "Gelöschte Rolle": "Deleted Role",
    "Gelöschter Kanal": "Deleted Channel",
    "Titel, Description und Zielkanal konfigurieren. Mitglieder öffnen über den Button ein Formular; die Einsendung wird ohne Discord-Namen oder Nutzer-ID im gewählten Kanal veröffentlicht.": "Configure the title, description, and destination channel. Members open a form using the button; submissions are published in the selected channel without Discord names or user IDs.",
    "Kanal für abgesendete Feedback-Nachrichten": "Channel for Submitted Feedback Messages",
    "Kanal, in dem das Feedback-Panel veröffentlicht wird": "Channel Where the Feedback Panel Is Published",
    "Feedback-Panel im ausgewählten Kanal veröffentlichen": "Publish Feedback Panel in Selected Channel",
    "Im Feedback-Kanal werden nur der Feedback-Text, der konfigurierte Titel und der Zeitpunkt angezeigt. Der Bot hängt keine Absender-ID und keinen Benutzernamen an. Beachte: Discord selbst und Server-Administratoren mit Zugriff auf Logs oder externe Protokolle können außerhalb dieser Nachricht eventuell technische Informationen sehen.": "The feedback channel displays only the feedback text, configured title, and timestamp. The bot does not attach a sender ID or username. Note: Discord itself and server administrators with access to logs or external records may be able to see technical information outside this message.",
    "Rolle aus Ping-Schutz entfernen": "Remove Role from Ping Protection",
    "Nicht mehr schützen": "Stop Protecting",
    "Noch keine geschützten Rollen hinzugefügt.": "No protected roles have been added yet.",
    "Noch keine geschützten Personen hinzugefügt.": "No protected people have been added yet.",
    "Geschützte Personen: ": "Protected People: ",
    "Standardmäßig ist der Ping-Schutz ausgeschaltet und es sind keine Rollen oder Personen geschützt. Schalte ihn manuell ein und wähle die gewünschten Rollen oder Personen aus.": "Ping protection is disabled by default, and no roles or people are protected. Enable it manually and select the roles or people you want to protect.",
    "Geschützte Rollen": "Protected Roles",
    "Keine Rollen verfügbar.": "No roles available.",
    "Rollen ausgewählt. Einfach anklicken, kein Strg/Cmd nötig.": "roles selected. Simply click; no Ctrl/Cmd key is needed.",
    "Aktuell geschützte Rollen": "Currently Protected Roles",
    "Geschützte Personen": "Protected People",
    "Keine Personen verfügbar.": "No people available.",
    "Personen ausgewählt. Einfach anklicken, kein Strg/Cmd nötig.": "people selected. Simply click; no Ctrl/Cmd key is needed.",
    "Hinweis: Mitglieder mit „Nachrichten verwalten“ sind ausgenommen. IronWolf braucht im betroffenen Kanal „Nachrichten verwalten“, um Pings zu löschen. DMs können durch Privatsphäre-Einstellungen blockiert sein.": "Note: Members with Manage Messages permission are exempt. IronWolf needs Manage Messages in the affected channel to delete pings. DMs may be blocked by privacy settings.",
    "Passe die Dashboard-Akzentfarbe und die verschiedenen Button-Farben an. Die Änderungen betreffen nur die Dashboard-Oberfläche.": "Customize the dashboard accent color and button colors. These changes affect only the dashboard interface.",
    "Standard-Button": "Primary Button",
    "Sekundärer Button": "Secondary Button",
    "Warn-Button": "Warning Button",
    "Embed und Discord-Buttons erstellen →": "Create Embed and Discord Buttons →",
    "Button-Typ": "Button Type",
    "Rolle vergeben": "Assign Role",
    "Link öffnen": "Open Link",
    "Button-Text": "Button Text",
    "Jetzt verifizieren": "Verify Now",
    "Rolle auswählen (optional)": "Select Role (Optional)",
    "Button-Farbe": "Button Color",
    "Blau": "Blue",
    "Grau": "Gray",
    "Grün": "Green",
    "Rot": "Red",
    "Weiteren Button hinzufügen": "Add Another Button",
    "Bis zu 5 Buttons. Rollen-Buttons sind optional und benötigen „Rollen verwalten“ für den Bot. Du kannst die Nachricht auch ganz ohne Buttons senden. Link-Buttons öffnen eine HTTPS-Seite.": "Up to five buttons. Role buttons are optional and require Manage Roles permission for the bot. You can also send the message without buttons. Link buttons open an HTTPS page.",
    "Nachricht erstellen": "Create Message",
    "Erstelle eine Discord-Nachricht wie in einem visuellen Editor: Inhalt links bearbeiten, Vorschau rechts ansehen und am Ende direkt senden.": "Create a Discord message in a visual editor: edit the content on the left, preview it on the right, and send it directly when ready.",
    "Wo soll die Nachricht hin?": "Where Should the Message Go?",
    "Discord-Kanal": "Discord Channel",
    "Wähle den Kanal, in dem der Bot die Nachricht veröffentlichen soll.": "Select the channel where the bot should publish the message.",
    "Nachricht gestalten": "Design the Message",
    "Nachrichtentext": "Message Text",
    "Schreibe hier deine Nachricht …": "Write your message here…",
    "Normale Discord-Nachricht, maximal 2000 Zeichen.": "Standard Discord message, maximum 2,000 characters.",
    "Überschrift": "Heading",
    "z. B. Willkommen auf dem Server!": "e.g. Welcome to the Server!",
    "Erkläre hier, was Mitglieder tun sollen …": "Explain what members should do here…",
    "Du kannst nur normalen Text, nur einen Embed oder beides zusammen senden.": "You can send plain text, an embed, or both together.",
    "Buttons hinzufügen": "Add Buttons",
    "Füge nur die Buttons hinzu, die du brauchst. Wähle einen Button-Typ; unnötige Felder werden automatisch ausgeblendet.": "Add only the buttons you need. Choose a button type; irrelevant fields are hidden automatically.",
    "Nachricht jetzt senden": "Send Message Now",
    "Live-Vorschau · Discord": "Live Preview · Discord",
    "Deine Nachricht erscheint hier …": "Your message will appear here…",
    "Die Vorschau ist eine ungefähre Darstellung. Das tatsächliche Aussehen richtet sich nach Discord.": "This is an approximate preview. The final appearance is determined by Discord.",
    "Protokolliert IronWolf-Befehle, die in den ausgewählten Textkanälen ausgeführt werden. ": "Logs IronWolf commands executed in the selected text channels. ",
    "Log-Kanal auswählen": "Select Log Channel",
    "Überwachte Kanäle (Mehrfachauswahl mit Strg/Cmd)": "Monitored Channels (Multi-select with Ctrl/Cmd)",
    "Wähle einen oder mehrere Kanäle. Befehle außerhalb dieser Kanäle werden nicht protokolliert. ": "Select one or more channels. Commands outside these channels are not logged. ",
    "Die letzten 200 gespeicherten Dashboard-Änderungen.": "The last 200 saved dashboard changes.",
    "Noch keine protokollierten Änderungen. Änderungen ab diesem Update werden gespeichert.": "No changes have been logged yet. Changes will be recorded from this update onward.",
    "Mitglieder (ohne Bots)": "Members (Excluding Bots)",
    "Mitglieder (Discord-Cache)": "Members (Discord Cache)",
    "Enablede Befehle": "Enabled Commands",
    "Erfasste Nachrichten": "Tracked Messages",
    "Mitglieder mit Enableditätsdaten": "Members with Activity Data",
    "Die Namen werden etwa alle fünf Minuten aktualisiert.": "Names are updated approximately every five minutes.",
    "Statistikkanäle speichern": "Save Statistics Channels",
    "Beispiele": "Examples",
    "Der Bot benötigt „Kanäle verwalten“. Die Mitglieder- und Bot-Zahlen richten sich nach den Mitgliederdaten, die Discord dem Bot bereitstellt.": "The bot needs Manage Channels permission. Member and bot counts are based on the member data Discord provides to the bot.",
    "Automatische Verwarnung nach (Minuten, 1–60)": "Automatic Warning After (Minutes, 1–60)",
    "Verwarnungszeit speichern": "Save Warning Delay",
    "Nachricht bei Pausenende": "Message When Break Ends",
    "Platzhalter: {mention}, {name}, {warning_minutes}": "Placeholders: {mention}, {name}, {warning_minutes}",
    "Panel löschen": "Delete Panel",
    "aktive Schichten": "Active Shifts",
    "Erstelle und verwalte Schicht-Panels direkt im Dashboard. Check-ins, Pausen, Rückmeldungen und Warnungen werden vom Discord-Bot erfasst und im gewählten Protokollkanal gespeichert.": "Create and manage shift panels directly in the dashboard. Check-ins, breaks, responses, and warnings are tracked by the Discord bot and saved in the selected log channel.",
    "Schicht-Panels": "Shift Panels",
    "Neues Schicht-Panel": "New Shift Panel",
    "Panel-Kanal": "Panel Channel",
    "Protokoll-Kanal": "Log Channel",
    "Deine Pause ist vorbei. Bist du wieder einsatzbereit? Bitte bestätige mit „Ja“. Wenn du nicht innerhalb von {warning_minutes} Minuten reagierst, erhältst du automatisch eine Verwarnung.": "Your break has ended. Are you ready to resume? Please confirm with “Yes”. If you do not respond within {warning_minutes} minutes, you will receive an automatic warning.",
    "Warnung bei „Nein“ aktivieren": "Enable Warning for “No”",
    "Nach drei Warnungen wird die Schicht automatisch beendet.": "After three warnings, the shift will end automatically.",
    "Schicht-Panel erstellen und in Discord veröffentlichen": "Create Shift Panel and Publish to Discord",
    "Existing shift panels": "Existing Shift Panels",
    "Noch keine Schicht-Panels erstellt.": "No shift panels have been created yet.",
    "Server-Booster": "Server Boosters",
    "Konfiguriere die Nachricht bei einem neuen Boost und optional eine Booster-Rolle.": "Configure the message sent for a new boost and optionally assign a booster role.",
    "Booster-Rolle (optional)": "Booster Role (Optional)",
    "Boost-Nachricht": "Boost Message",
    "Platzhalter: {mention} für das Mitglied und {server} für den Servernamen.": "Placeholders: {mention} for the member and {server} for the server name.",
    "Quick Support ist ein eigenständiger Support-Kanal und unabhängig vom Ticket-Modul. Mitglieder schreiben direkt in den ausgewählten Kanal; die ausgewählte Support-Rolle wird benachrichtigt.": "Quick Support is a standalone support channel and is independent of the ticket module. Members write directly in the selected channel, and the selected support role is notified.",
    "Eigenständigen Support-Kanal konfigurieren": "Configure Standalone Support Channel",
    "Quick-Support-Kanal": "Quick Support Channel",
    "Wenn ein Mitglied im ausgewählten Kanal schreibt, wird die Support-Rolle höchstens einmal alle fünf Minuten pro Mitglied benachrichtigt. Ticket-Panels und Ticket-Einstellungen werden dafür nicht verwendet.": "When a member writes in the selected channel, the support role is notified no more than once every five minutes per member. Ticket panels and ticket settings are not used.",
    "Aktuelle Konfiguration": "Current Configuration",
    "KI-Assistent für diesen Server aktivieren": "Enable AI Assistant for This Server",
    "KI-Einstellungen speichern": "Save AI Settings",
    "Wissen manuell hinzufügen": "Add Knowledge Manually",
    "Wissen speichern": "Save Knowledge",
    "Eintrag löschen": "Delete Entry",
    "Noch keine Einträge vorhanden.": "No entries available yet.",
    "Zu Favoriten hinzufügen": "Add to Favorites",
    "Emoji-Auswahl öffnen": "Open Emoji Picker",
    "Geschlossene Tickets": "Closed Tickets",
    "Die letzten 12 geschlossenen Tickets auf einen Blick.": "The last 12 closed tickets at a glance.",
    "Neues Panel": "New Panel",
    "Panel-Einstellungen": "Panel Settings",
    "Bearbeite Titel, Description, Anfragearten, Ticket-Kategorie und Support role. Im Ticket können Teammitglieder private Notizen speichern; beim Schließen werden Transcript und Bearbeitungszeit protokolliert.": "Edit the title, description, request types, ticket category, and support role. Team members can save private notes in tickets; when a ticket is closed, the transcript and handling time are recorded.",
    "Neues Ticket-Panel erstellen": "Create New Ticket Panel",
    "Standard-Support-Rolle verwenden": "Use Default Support Role",
    "Keine Prioritätsrolle": "No Priority Role",
    "Ticket-Panel erstellen und veröffentlichen": "Create and Publish Ticket Panel",
    "Bestehende Ticket-Panels": "Existing Ticket Panels",
    "Jedes Panel lässt sich einzeln öffnen und bearbeiten.": "Each panel can be opened and edited individually.",
    "Ticket-Panel und seine Nachricht wirklich löschen?": "Are you sure you want to delete this ticket panel and its message?",
    "Datenschutzerklärung": "Privacy Policy",

    "Steam-Verknüpfung ist noch nicht konfiguriert. Setze in Railway ": "Steam linking is not configured yet. Set in Railway ",
    " auf die öffentliche HTTPS-Adresse ": " to the public HTTPS address ",
    "Steam kann nur über einen Verifizierungsbutton innerhalb eines Discord Serverss verknüpft werden.": "Steam can only be linked through a verification button inside a Discord server.",
    "Der Verknüpfungslink wurde bereits verwendet oder ist abgelaufen.": "This linking URL has already been used or has expired.",
    "Dieses Steam-Konto ist bereits mit einem anderen Discord-Konto verknüpft.": "This Steam account is already linked to another Discord account.",
    "Ungültiger oder fehlender Verknüpfungslink.": "Invalid or missing linking URL.",
    "Link abgelaufen": "Link expired",
    "Dieser Steam-Link ist ungültig, abgelaufen oder wurde bereits verwendet. Starte die Verknüpfung erneut über Discord.": "This Steam link is invalid, expired, or has already been used. Restart the linking process through Discord.",
    "Steam-Verknüpfung nicht eingerichtet": "Steam linking is not configured",
    "Ungültiger oder fehlender Verknüpfungstoken.": "Invalid or missing linking token.",
    "Verknüpfung nicht möglich": "Unable to link account",
    "Der Link ist abgelaufen oder wurde bereits verwendet. Starte den Vorgang erneut über Discord.": "The link has expired or has already been used. Restart the process through Discord.",
    "Link bereits verwendet": "Link already used",
    "Dieser Link wurde bereits verwendet oder ist abgelaufen. Starte den Vorgang erneut über Discord.": "This link has already been used or has expired. Restart the process through Discord.",
    "Steam wurde verknüpft, aber Discord hat die Nickname-Änderung abgelehnt. Prüfe „Spitznamen verwalten“ und die Rollen-Hierarchie des Bots; Details stehen in den Railway-Logs.": "Steam was linked, but Discord rejected the nickname change. Check Manage Nicknames and the bot's role hierarchy; see the Railway logs for details.",
    "Steam wurde verknüpft, aber IronWolf konnte keinen öffentlichen Steam-Profilnamen abrufen. Stelle dein Steam-Profil auf öffentlich und versuche es erneut.": "Steam was linked, but IronWolf could not retrieve a public Steam profile name. Set your Steam profile to public and try again.",
    "Das Steam-Konto wurde gespeichert, aber die Discord-Aktion konnte nicht vollständig ausgeführt werden. Prüfe Bot-Berechtigungen und Rollen-Hierarchie sowie die Railway-Logs.": "The Steam account was saved, but the Discord action could not be completed. Check bot permissions, role hierarchy, and Railway logs.",
    "Deine Steam-ID ": "Your Steam ID ",
    "Du kannst dieses Fenster jetzt schließen.": "You can close this window now.",
    "Roblox ist noch nicht konfiguriert. Prüfe ROBLOX_CLIENT_ID, ROBLOX_CLIENT_SECRET ": "Roblox is not configured yet. Check ROBLOX_CLIENT_ID and ROBLOX_CLIENT_SECRET ",
    "Roblox kann nur über einen Verifizierungsbutton innerhalb eines Discord Serverss verknüpft werden.": "Roblox can only be linked through a verification button inside a Discord server.",
    "Dieses Roblox-Konto ist bereits mit einem anderen Discord-Konto verknüpft.": "This Roblox account is already linked to another Discord account.",
    "Link ungültig oder abgelaufen": "Invalid or expired link",
    "Anmeldung abgebrochen": "Sign-in cancelled",
    "Du hast die Roblox-Verknüpfung abgebrochen. Starte sie erneut über Discord.": "You cancelled Roblox linking. Restart it through Discord.",
    "Roblox hat keinen gültigen Autorisierungscode zurückgegeben.": "Roblox did not return a valid authorization code.",
    "Roblox wurde verknüpft, aber Discord hat die Nickname-Änderung abgelehnt. Prüfe „Spitznamen verwalten“ und die Rollen-Hierarchie des Bots; Details stehen in den Railway-Logs.": "Roblox was linked, but Discord rejected the nickname change. Check Manage Nicknames and the bot's role hierarchy; see the Railway logs for details.",
    "Roblox wurde verknüpft, aber IronWolf hat keinen Roblox-Nutzernamen für die Nickname-Änderung erhalten. Prüfe die Roblox-Profilantwort und die Railway-Logs.": "Roblox was linked, but IronWolf did not receive a Roblox username for the nickname change. Check the Roblox profile response and Railway logs.",
    "Das Roblox-Konto wurde gespeichert. Wähle im Dashboard eine Verifizierungsrolle aus.": "The Roblox account was saved. Select a verification role in the dashboard.",
    "Das Roblox-Konto wurde gespeichert, aber die Discord-Aktion konnte nicht vollständig ausgeführt werden. Prüfe Bot-Berechtigungen und Rollen-Hierarchie sowie die Railway-Logs.": "The Roblox account was saved, but the Discord action could not be completed. Check bot permissions, role hierarchy, and Railway logs.",
    "Dein Roblox-Konto ": "Your Roblox account ",
    "🔐 **Roblox sicher verknüpfen**\\n": "🔐 **Securely link Roblox**\\n",
    "Öffne den Link und melde dich direkt bei Roblox an. ": "Open the link and sign in directly with Roblox. ",
    "IronWolf fragt nur die Roblox-Profilidentität ab, niemals dein Passwort. ": "IronWolf only requests your Roblox profile identity, never your password. ",
    "Der Link ist 10 Minuten gültig und einmalig.\\n": "The link is valid for 10 minutes and can only be used once.\\n",
    "🔐 **Steam sicher verknüpfen**\\n": "🔐 **Securely link Steam**\\n",
    "Öffne diesen Link und melde dich direkt bei Steam an. ": "Open this link and sign in directly with Steam. ",
    "Dein Steam-Passwort wird niemals an IronWolf übermittelt. ": "Your Steam password is never shared with IronWolf. ",
    "Der Link ist 10 Minuten gültig und kann nur einmal verwendet werden.\\n": "The link is valid for 10 minutes and can only be used once.\\n",
    "Support öffnen": "Open Support",
    "Serverbezogene Einstellungen mit Formularen ändern": "Change server-specific settings using forms",
    "Prüfe deine Discord-Rechte und ob IronWolf auf dem Server ist.": "Check your Discord permissions and make sure IronWolf is on the server.",
    "Kanäle & Protokolle": "Channels & Logs",
    "Temporäre Sprachkanäle": "Temporary Voice Channels",
    "Zurück zu den Einstellungen": "Back to Settings",
    "🎨 KI & Kreativität": "🎨 AI & Creativity",
    "Gültig bis": "Valid Until",
    "Gefährliche Aktionen benötigen zusätzliche Bestätigung und passende Rechte.": "Dangerous actions require additional confirmation and appropriate permissions.",
    "Die Anmeldung erfolgt über Discord. Du kannst nur Server verwalten, auf denen du „Server verwalten“ oder Administrator-Rechte besitzt und auf denen der Bot online ist.": "Sign in through Discord. You can manage only servers where you have Manage Server or Administrator permissions and the bot is online.",
    "Einmalige Einrichtung nötig": "One-Time Setup Required",
    "Hier steuerst du deine verbundenen Discord Servers bequem über eine Oberfläche.": "Manage your connected Discord servers from one convenient interface.",
    "Premium für mehrere Discord-Konten vergeben": "Grant Premium to Multiple Discord Accounts",
    "Du kannst mehrere IDs gleichzeitig einfügen – jeweils eine pro Zeile oder getrennt durch Komma oder Leerzeichen.": "You can enter multiple IDs at once, one per line or separated by commas or spaces.",
    "Premium für alle IDs freischalten": "Enable Premium for All IDs",
    "Maximal 100 IDs pro Vorgang. Bereits vorhandenes Premium wird um weitere 365 Tage verlängert.": "A maximum of 100 IDs can be processed at once. Existing Premium access is extended by another 365 days.",
    "Premium-Zugänge zentral verwalten.": "Manage Premium access centrally.",
    "Nur manuell über das Dashboard vergebene Premium-Zugänge können hier widerrufen werden.": "Only Premium access granted manually through the dashboard can be revoked here.",
    "Geschützt": "Protected",
    "Für diese ID wurde keine Admin-Freischaltung gefunden.": "No administrator grant was found for this ID.",
    "Premium ist für dieses Discord-Konto nicht freigeschaltet. Bitte wende dich an den Support.": "Premium is not enabled for this Discord account. Please contact support.",
    "Enabled für diesen Server": "Enabled for this server",
    "Konto berechtigt, Server noch nicht verknüpft": "Account eligible; server not linked yet",
    "Premium ist auf diesem Server bis einschließlich ": "Premium is active on this server through ",
    "Dieser Server ist mit deinem Premium-Konto verknüpft. Dein Kontoplan wird automatisch angezeigt.": "This server is linked to your Premium account. Your account plan is shown automatically.",
    "Die kostenlose Testphase ist für diesen Server aktiv. Es ist keine weitere Aktion nötig.": "The free trial is active for this server. No further action is required.",
    "Dieser Server ist bereits mit einem anderen Discord-Konto verknüpft. Die Verknüpfung wird nicht automatisch überschrieben.": "This server is already linked to another Discord account. The existing link will not be overwritten automatically.",
    "Dieser Server wurde manuell für Premium freigeschaltet. Alle Premium-Module sind verfügbar.": "This server has been manually granted Premium access. All Premium modules are available.",
    "Mein Premium-Konto mit diesem Server verknüpfen": "Link my Premium account to this server",
    "Alle Premium-Module sind gesperrt, bis du Premium verknüpfst oder die kostenlose Testphase startest. Die 15 Tage beginnen erst nach deinem Klick.": "All Premium modules remain locked until you link Premium or start the free trial. The 15 days begin only after you click.",
    "Die kostenlose 15-Tage-Testphase wurde bereits verwendet und ist abgelaufen. Alle Premium-Module sind gesperrt. Wende dich an den Support für Premium.": "The free 15-day trial has already been used and has expired. All Premium modules are locked. Contact support for Premium.",
    "Änderung gespeichert": "Change saved",
    "Einladungslink öffnen ↗": "Open Invite Link ↗",
    "IRONWOLF · ADMIN BEREICH": "IRONWOLF · ADMIN AREA",
    "Server insgesamt": "Total Servers",
    "Mitglieder insgesamt": "Total Members",
    "Die Liste wird aus den tatsächlich geladenen Bot-Befehlen erstellt.": "The list is generated from the bot commands that are actually loaded.",
    "Die Daten werden ausschließlich zur Kontoverknüpfung und Verifizierung in Discord verwendet. Abhängig von der Serverkonfiguration kann IronWolf nach erfolgreicher Verifizierung eine Discord-Rolle vergeben und den Discord-Nickname auf den verifizierten Roblox-Benutzernamen setzen.": "The data is used only for account linking and verification in Discord. Depending on the server configuration, IronWolf may assign a Discord role after successful verification and set the Discord nickname to the verified Roblox username.",
    "Verknüpfungsdaten werden in der vom Betreiber gehosteten Anwendungsumgebung gespeichert und sind für die Verifizierungsfunktion erforderlich. Sie werden nicht verkauft. Daten können durch die für den Betrieb notwendige Hosting-Infrastruktur verarbeitet werden. Eine Weitergabe erfolgt nur, soweit sie für die Funktion erforderlich ist, gesetzlich vorgeschrieben wird oder du sie selbst veranlasst.": "Linking data is stored in the operator-hosted application environment and is required for verification. It is not sold. Data may be processed by the hosting infrastructure required to operate the service. Data is shared only when necessary for the service, required by law, or initiated by you.",
    "Die Verknüpfung ist freiwillig. Du kannst die Autorisierung auf Roblox abbrechen, bevor du zustimmst. Ohne Zustimmung kann die Roblox-Verifizierung nicht abgeschlossen werden.": "Linking is optional. You can cancel authorization on Roblox before consenting. Roblox verification cannot be completed without your consent.",
    "Für Datenschutzanfragen nutze zunächst das ": "For privacy requests, first use the ",
    "Datenschutzerklärung": "Privacy Policy",
    "Du darfst den Dienst nicht zur Täuschung, zum Umgehen von Sicherheitsmaßnahmen, zur unbefugten Kontonutzung oder für rechtswidrige Zwecke verwenden. Versuche nicht, den OAuth-Ablauf zu manipulieren oder fremde Konten zu verknüpfen.": "You may not use the service for deception, bypassing security measures, unauthorized account use, or unlawful purposes. Do not attempt to manipulate the OAuth flow or link accounts that do not belong to you.",
    "Verfügbarkeit und Änderungen": "Availability and Changes",
    "Der Dienst wird ohne Garantie einer ununterbrochenen Verfügbarkeit bereitgestellt. Funktionen können aus Sicherheits-, Wartungs- oder technischen Gründen geändert oder eingestellt werden.": "The service is provided without a guarantee of uninterrupted availability. Features may be changed or discontinued for security, maintenance, or technical reasons.",
    "Roblox und Discord sind eigenständige Dienste und unterliegen ihren jeweiligen Nutzungsbedingungen und Datenschutzbestimmungen. IronWolf wird nicht von Roblox oder Discord betrieben oder offiziell unterstützt, sofern nicht ausdrücklich anders angegeben.": "Roblox and Discord are independent services subject to their own terms of service and privacy policies. IronWolf is not operated or officially supported by Roblox or Discord unless explicitly stated otherwise.",
    "Die Statistik ist zusammengefasst.": "Statistics are aggregated.",
    "Es werden keine Discord-ID, kein Name und keine IP-Adresse im Feedback-Datensatz gespeichert. Die Statistik ist zusammengefasst.": "No Discord ID, name, or IP address is stored in feedback records. Statistics are aggregated.",
    "Was du hier machen kannst": "What You Can Do Here",
    "Prefix- und Slash-Befehle einzeln aktivieren/deaktivieren": "Enable or disable prefix and slash commands individually",
    "Neue Python-Modulvorlagen erstellen und herunterladen": "Create and download new Python module templates",
    "Lade IronWolf zuerst auf diesen Server ein. Danach kannst du die Module öffnen.": "Invite IronWolf to this server first. You can then open the modules.",
    "Einstellungen, Befehle und Module verwalten": "Manage Settings, Commands, and Modules",
    "Server öffnen": "Open Server",
    "ERSTER SCHRITT": "FIRST STEP",
    "IronWolf zuerst einladen": "Invite IronWolf First",
    "Bevor du das Dashboard nutzen kannst, muss der Bot auf mindestens einem Server sein, den du verwalten darfst.": "Before you can use the dashboard, the bot must be in at least one server that you are allowed to manage.",
    "1. Wähle unten deinen Server. 2. Lade IronWolf ein. 3. Kehre hierher zurück und öffne anschließend das Dashboard.": "1. Select your server below. 2. Invite IronWolf. 3. Return here and open the dashboard.",
    "Server auswählen": "Select Server",
    "Anonym absenden": "Submit Anonymously",
    "Bereich": "Category",
    "Allgemein": "General",
    "Ticketsystem": "Ticket System",
    "Verifizierung": "Verification",
    "Bewertung": "Rating",
    "Gefällt mir": "Like",
    "Verbesserungsbedarf": "Needs Improvement",
    "Kommentar (optional; bitte keine persönlichen Daten eintragen)": "Comment (optional; do not enter personal information)",
    "Was können wir verbessern?": "What can we improve?",
    "Alle Bewertungen": "All Ratings",
    "Gefallen": "Likes",
    "Nach Bereich": "By Category",
    "Hier siehst du den tatsächlichen Premium-Status jedes Servers – einschließlich kostenlosem Aktions-Premium, Großserver-Premium und Testphasen. ": "Here you can see the actual Premium status of each server, including promotional Premium, large-server Premium, and trials. ",
    "Discord-Server auswählen": "Select Discord Server",
    "Der Bot ist aktuell mit keinem Discord-Server verbunden.": "The bot is not currently connected to any Discord server.",
    "Premium für ": "Premium for ",
    "Dieser Server hat Premium. Alle Premium-Module sind verfügbar.": "This server has Premium. All Premium modules are available.",
    "Dieser Server hat aktuell kostenloses Premium. Alle Premium-Module sind während des Aktionszeitraums freigeschaltet.": "This server currently has free Premium. All Premium modules are unlocked during the promotional period.",
    "Das kostenlose Premium läuft bis einschließlich ": "Free Premium is active through ",
    "Alle Premium-Module sind gesperrt, bis der Server zentral freigeschaltet wird oder du die kostenlose Testphase startest.": "All Premium modules remain locked until the server is granted access centrally or you start the free trial.",
    "Die kostenlose Testphase wurde bereits verwendet und ist abgelaufen. Alle Premium-Module sind gesperrt. Wende dich an den Support für Premium.": "The free trial has already been used and has expired. All Premium modules are locked. Contact support for Premium.",
    "Geplante Nachrichten sind eine Premium-Funktion. Verknüpfe zuerst dein berechtigtes Konto auf der Premium-Seite.": "Scheduled messages are a Premium feature. First link your eligible account on the Premium page.",
    "Textkanal auswählen": "Select Text Channel",
    "Veröffentliche automatisch wiederkehrende Server-Ankündigungen. Die erste Nachricht wird erst nach dem gewählten Intervall gesendet.": "Automatically publish recurring server announcements. The first message is sent only after the selected interval.",
    "Nachricht": "Message",
    "Vorlagenname (optional)": "Template Name (Optional)",
    "z. B. Wöchentliche Ankündigung": "e.g. Weekly Announcement",
    "Automation speichern": "Save Automation",
    "Als Vorlage speichern": "Save as Template",
    "Gespeicherte Nachrichtenvorlagen": "Saved Message Templates",
    "Vorlagen können in die Automation geladen oder dupliziert werden. Beim Laden bleibt die Automation zunächst deaktiviert.": "Templates can be loaded into the automation or duplicated. The automation remains disabled when a template is loaded.",
    "Teamrolle auswählen": "Select Team Role",
    "Prüfkanal auswählen": "Select Review Channel",
    "Kein zusätzlicher Kanal": "No Additional Channel",
    "/ausweis veröffentlicht das Antrags-Panel. Mitglieder klicken auf „Ausweis beantragen“ und beantworten bis zu 10 Fragen privat per DM. Die Antworten werden auf einem gemeinsamen Ausweisbild zusammengefasst. Standardmäßig ist das System aus.": "/ausweis publishes the application panel. Members click Apply for ID Card and answer up to 10 questions privately by DM. The answers are combined into a single ID card image. The system is disabled by default.",
    "Ausweis-Titel": "ID Card Title",
    "Ausstellung": "Issuing",
    "Anträge automatisch genehmigen und Ausweis direkt erstellen": "Automatically approve applications and create the ID card immediately",
    "Teamrolle für manuelle Prüfung": "Team Role for Manual Review",
    "Der Ausgabekanal ist optional und erhält den fertigen Ausweis inklusive Antworten. Bei manueller Prüfung müssen Teamrolle und Prüfkanal gesetzt sein. Admins und Server-Verwalter können ebenfalls prüfen.": "The output channel is optional and receives the completed ID card with its answers. For manual review, a team role and review channel must be selected. Administrators and server managers can also review applications.",
    "Auf dem Ausweis erscheinen ausschließlich die Überschriften und Antworten deiner eigenen Formularfragen. Du bestimmst selbst, welche Angaben abgefragt und angezeigt werden.": "Only the headings and answers from your own form questions appear on the ID card. You decide which details are requested and displayed.",
    "Digitaler RP-Ausweis": "Digital RP ID Card",
    "Lege fest, welche Fragen Mitglieder beim Antrag beantworten. Die jeweilige Überschrift erscheint später direkt als Feldtitel auf dem Ausweisbild. Wähle getrennt den Kanal für das Antrags-Panel und den Kanal, in dem fertige Ausweisbilder veröffentlicht werden. Beim Speichern wird das Panel im Panel-Kanal erstellt oder aktualisiert.": "Choose which questions members must answer when applying. Each heading appears as a field label on the ID card image. Select the application panel channel and the channel where completed ID card images will be published separately. Saving creates or updates the panel in the selected channel.",
    "Kanal für das Ausweis-Panel (Button „Ausweis beantragen“)": "Channel for the ID Card Panel (Apply for ID Card button)",
    "Kanal für fertige Ausweisbilder": "Channel for Completed ID Card Images",
    "Überschrift auf dem Ausweis": "ID Card Heading",
    "Beispiel: Überschrift „Haustiere“, Antwort „Ja“. Auf dem Ausweis steht dann unter HAUSTIERE der Wert JA. Für Roblox User-ID wird eine rein numerische Antwort geprüft.": "Example: heading “Pets”, answer “Yes”. The ID card will show YES under PETS. Roblox User ID answers are validated as numbers only.",
    "Ausweisfragen speichern": "Save ID Card Questions",
    "Zur Serverübersicht": "Back to Server Overview",
    "Zielkategorie für neue Räume": "Destination Category for New Rooms",
    "Wenn keine Kategorie gewählt wird, übernimmt der neue Raum die Kategorie des Trigger-Kanals. Der Bot benötigt „Kanäle verwalten“, „Kanäle ansehen“, „Verbinden“ und „Mitglieder verschieben“.": "If no category is selected, the new room inherits the trigger channel's category. The bot needs Manage Channels, View Channels, Connect, and Move Members permissions.",
    "Lege fest, in welcher Zeitzone der Bot Zeiten für diesen Server anzeigen und verwenden soll. Diese Einstellung betrifft nur die Bot-Konfiguration.": "Choose the time zone the bot should use to display and process times for this server. This setting affects only the bot configuration.",
    "Du bearbeitest ausschließlich dieses Schutzmodul. AutoMod, Anti-Spam und Anti-Flood sind hier zu einem gemeinsamen Modul zusammengefasst.": "You are editing only this protection module. AutoMod, Anti-Spam, and Anti-Flood are combined into one module here.",
    "Ein gemeinsames Schutzmodul: AutoMod, Anti-Spam und Anti-Flood arbeiten zusammen und werden über einen einzigen Schalter gesteuert.": "A unified protection module: AutoMod, Anti-Spam, and Anti-Flood work together and are controlled by a single toggle.",
    "Scam-Links und verdächtige Domains erkennen": "Detect scam links and suspicious domains",
    "Log-Kanal für diese Kategorie": "Log Channel for This Category",
    "Öffne eine Kategorie, um sie einzeln ein- oder auszuschalten. Ausgeschaltete Kategorien erzeugen keine Einträge. Ticket-Nachrichten werden aus Datenschutzgründen nicht mitgeloggt.": "Open a category to enable or disable it individually. Disabled categories do not create log entries. Ticket messages are not logged for privacy reasons.",
    "Füge den Discord-Webhook ein, den du beim Kauf des Notruf-Hamburg-Pakets erhalten hast, und wähle den zugehörigen Zielkanal. Discord-Webhooks sind fest an einen Kanal gebunden; der ausgewählte Kanal muss deshalb zum Webhook passen.": "Paste the Discord webhook you received when purchasing the Notruf Hamburg package and select its destination channel. Discord webhooks are bound to a specific channel, so the selected channel must match the webhook.",
    "Die Webhook-URL wird vertraulich gespeichert und auf der Website nicht wieder angezeigt. Der Test prüft die Verbindung und sendet eine Testnachricht.": "The webhook URL is stored securely and is not shown again on the website. The test checks the connection and sends a test message.",
    "z. B. Gaming, Ankündigungen oder Verifiziert": "e.g. Gaming, Announcements, or Verified",
    "Was wurde zuletzt gemacht?": "Recent Activity",
    "Die letzten Änderungen an den Einstellungen dieses Discord-Servers.": "The latest changes to this Discord server's settings.",
    "Hier erscheinen Änderungen, sobald Einstellungen über das Dashboard gespeichert werden.": "Changes will appear here as soon as settings are saved through the dashboard.",
    "Änderungsprotokoll öffnen →": "Open Change Log →",
    "Wähle ein Schutzmodul aus, um dessen Einstellungen direkt zu öffnen.": "Select a protection module to open its settings directly.",
    "Honeypot-Schutz": "Honeypot Protection",
    "Wie bei Honeypot-Bots dient dieser Lockkanal als Falle: Normale Mitglieder sollen dort nicht schreiben. Wenn jemand es trotzdem tut, führt IronWolf die gewählte Aktion aus. Stelle sicher, dass der Kanal für normale Mitglieder verborgen ist und nur der Bot ihn lesen kann.": "Like other honeypot bots, this locked channel acts as a trap: regular members should not be able to write there. If someone does, IronWolf performs the selected action. Make sure the channel is hidden from regular members and only the bot can read it.",
    "Nachricht für den Honeypot-Kanal": "Message for the Honeypot Channel",
    "Diese Ausnahmen gelten nur für Honeypot. Suche nach Namen und hake die gewünschten Einträge an.": "These exceptions apply only to the honeypot. Search by name and select the entries you want.",
    "Einstellungen speichern": "Save Settings",
    "Nachricht veröffentlichen": "Publish Message",
    "Deine Nachricht": "Your Message",
    "Schreibe hier die Nachricht, die im ausgewählten Kanal erscheinen soll …": "Write the message you want to appear in the selected channel…",
    "Maximal 2000 Zeichen. Die Nachricht wird vom Bot gesendet.": "Maximum 2,000 characters. The message will be sent by the bot.",
    "Auf diesem Server sind keine benutzerdefinierten Emojis verfügbar. Du kannst stattdessen ein normales Emoji eingeben.": "No custom emojis are available on this server. You can enter a standard emoji instead.",
    "Gelöschte Rolle": "Deleted Role",
    "Gelöschter Kanal": "Deleted Channel",
    "Titel, Description und Zielkanal konfigurieren. Mitglieder öffnen über den Button ein Formular; die Einsendung wird ohne Discord-Namen oder Nutzer-ID im gewählten Kanal veröffentlicht.": "Configure the title, description, and destination channel. Members open a form using the button; submissions are published in the selected channel without Discord names or user IDs.",
    "Kanal für abgesendete Feedback-Nachrichten": "Channel for Submitted Feedback Messages",
    "Kanal, in dem das Feedback-Panel veröffentlicht wird": "Channel Where the Feedback Panel Is Published",
    "Feedback-Panel im ausgewählten Kanal veröffentlichen": "Publish Feedback Panel in Selected Channel",
    "Im Feedback-Kanal werden nur der Feedback-Text, der konfigurierte Titel und der Zeitpunkt angezeigt. Der Bot hängt keine Absender-ID und keinen Benutzernamen an. Beachte: Discord selbst und Server-Administratoren mit Zugriff auf Logs oder externe Protokolle können außerhalb dieser Nachricht eventuell technische Informationen sehen.": "The feedback channel displays only the feedback text, configured title, and timestamp. The bot does not attach a sender ID or username. Note: Discord itself and server administrators with access to logs or external records may be able to see technical information outside this message.",
    "Rolle aus Ping-Schutz entfernen": "Remove Role from Ping Protection",
    "Nicht mehr schützen": "Stop Protecting",
    "Noch keine geschützten Rollen hinzugefügt.": "No protected roles have been added yet.",
    "Noch keine geschützten Personen hinzugefügt.": "No protected people have been added yet.",
    "Geschützte Personen: ": "Protected People: ",
    "Standardmäßig ist der Ping-Schutz ausgeschaltet und es sind keine Rollen oder Personen geschützt. Schalte ihn manuell ein und wähle die gewünschten Rollen oder Personen aus.": "Ping protection is disabled by default, and no roles or people are protected. Enable it manually and select the roles or people you want to protect.",
    "Geschützte Rollen": "Protected Roles",
    "Keine Rollen verfügbar.": "No roles available.",
    "Rollen ausgewählt. Einfach anklicken, kein Strg/Cmd nötig.": "roles selected. Simply click; no Ctrl/Cmd key is needed.",
    "Aktuell geschützte Rollen": "Currently Protected Roles",
    "Geschützte Personen": "Protected People",
    "Keine Personen verfügbar.": "No people available.",
    "Personen ausgewählt. Einfach anklicken, kein Strg/Cmd nötig.": "people selected. Simply click; no Ctrl/Cmd key is needed.",
    "Hinweis: Mitglieder mit „Nachrichten verwalten“ sind ausgenommen. IronWolf braucht im betroffenen Kanal „Nachrichten verwalten“, um Pings zu löschen. DMs können durch Privatsphäre-Einstellungen blockiert sein.": "Note: Members with Manage Messages permission are exempt. IronWolf needs Manage Messages in the affected channel to delete pings. DMs may be blocked by privacy settings.",
    "Passe die Dashboard-Akzentfarbe und die verschiedenen Button-Farben an. Die Änderungen betreffen nur die Dashboard-Oberfläche.": "Customize the dashboard accent color and button colors. These changes affect only the dashboard interface.",
    "Vorschau": "Preview",
    "Standard-Button": "Primary Button",
    "Sekundärer Button": "Secondary Button",
    "Warn-Button": "Warning Button",
    "Embed und Discord-Buttons erstellen →": "Create Embed and Discord Buttons →",
    "Button-Typ": "Button Type",
    "Rolle vergeben": "Assign Role",
    "Link öffnen": "Open Link",
    "Button-Text": "Button Text",
    "Jetzt verifizieren": "Verify Now",
    "Rolle auswählen (optional)": "Select Role (Optional)",
    "Button-Farbe": "Button Color",
    "Blau": "Blue",
    "Grau": "Gray",
    "Grün": "Green",
    "Rot": "Red",
    "Weiteren Button hinzufügen": "Add Another Button",
    "Bis zu 5 Buttons. Rollen-Buttons sind optional und benötigen „Rollen verwalten“ für den Bot. Du kannst die Nachricht auch ganz ohne Buttons senden. Link-Buttons öffnen eine HTTPS-Seite.": "Up to five buttons. Role buttons are optional and require Manage Roles permission for the bot. You can also send the message without buttons. Link buttons open an HTTPS page.",
    "Nachricht erstellen": "Create Message",
    "Erstelle eine Discord-Nachricht wie in einem visuellen Editor: Inhalt links bearbeiten, Vorschau rechts ansehen und am Ende direkt senden.": "Create a Discord message in a visual editor: edit the content on the left, preview it on the right, and send it directly when ready.",
    "Wo soll die Nachricht hin?": "Where Should the Message Go?",
    "Discord-Kanal": "Discord Channel",
    "Wähle den Kanal, in dem der Bot die Nachricht veröffentlichen soll.": "Select the channel where the bot should publish the message.",
    "Nachricht gestalten": "Design the Message",
    "Nachrichtentext": "Message Text",
    "Schreibe hier deine Nachricht …": "Write your message here…",
    "Normale Discord-Nachricht, maximal 2000 Zeichen.": "Standard Discord message, maximum 2,000 characters.",
    "Überschrift": "Heading",
    "z. B. Willkommen auf dem Server!": "e.g. Welcome to the Server!",
    "Erkläre hier, was Mitglieder tun sollen …": "Explain what members should do here…",
    "Du kannst nur normalen Text, nur einen Embed oder beides zusammen senden.": "You can send plain text, an embed, or both together.",
    "Buttons hinzufügen": "Add Buttons",
    "Füge nur die Buttons hinzu, die du brauchst. Wähle einen Button-Typ; unnötige Felder werden automatisch ausgeblendet.": "Add only the buttons you need. Choose a button type; irrelevant fields are hidden automatically.",
    "Nachricht jetzt senden": "Send Message Now",
    "Live-Vorschau · Discord": "Live Preview · Discord",
    "Deine Nachricht erscheint hier …": "Your message will appear here…",
    "Die Vorschau ist eine ungefähre Darstellung. Das tatsächliche Aussehen richtet sich nach Discord.": "This is an approximate preview. The final appearance is determined by Discord.",
    "Protokolliert IronWolf-Befehle, die in den ausgewählten Textkanälen ausgeführt werden. ": "Logs IronWolf commands executed in the selected text channels. ",
    "Log-Kanal auswählen": "Select Log Channel",
    "Überwachte Kanäle (Mehrfachauswahl mit Strg/Cmd)": "Monitored Channels (Multi-select with Ctrl/Cmd)",
    "Wähle einen oder mehrere Kanäle. Befehle außerhalb dieser Kanäle werden nicht protokolliert. ": "Select one or more channels. Commands outside these channels are not logged. ",
    "Die letzten 200 gespeicherten Dashboard-Änderungen.": "The last 200 saved dashboard changes.",
    "Noch keine protokollierten Änderungen. Änderungen ab diesem Update werden gespeichert.": "No changes have been logged yet. Changes will be recorded from this update onward.",
    "Mitglieder (ohne Bots)": "Members (Excluding Bots)",
    "Mitglieder (Discord-Cache)": "Members (Discord Cache)",
    "Enablede Befehle": "Enabled Commands",
    "Erfasste Nachrichten": "Tracked Messages",
    "Mitglieder mit Enableditätsdaten": "Members with Activity Data",
    "Die Namen werden etwa alle fünf Minuten aktualisiert.": "Names are updated approximately every five minutes.",
    "Statistikkanäle speichern": "Save Statistics Channels",
    "Beispiele": "Examples",
    "Der Bot benötigt „Kanäle verwalten“. Die Mitglieder- und Bot-Zahlen richten sich nach den Mitgliederdaten, die Discord dem Bot bereitstellt.": "The bot needs Manage Channels permission. Member and bot counts are based on the member data Discord provides to the bot.",
    "Automatische Verwarnung nach (Minuten, 1–60)": "Automatic Warning After (Minutes, 1–60)",
    "Verwarnungszeit speichern": "Save Warning Delay",
    "Nachricht bei Pausenende": "Message When Break Ends",
    "Platzhalter: {mention}, {name}, {warning_minutes}": "Placeholders: {mention}, {name}, {warning_minutes}",
    "Panel löschen": "Delete Panel",
    "aktive Schichten": "Active Shifts",
    "Erstelle und verwalte Schicht-Panels direkt im Dashboard. Check-ins, Pausen, Rückmeldungen und Warnungen werden vom Discord-Bot erfasst und im gewählten Protokollkanal gespeichert.": "Create and manage shift panels directly in the dashboard. Check-ins, breaks, responses, and warnings are tracked by the Discord bot and saved in the selected log channel.",
    "Schicht-Panels": "Shift Panels",
    "Neues Schicht-Panel": "New Shift Panel",
    "Panel-Kanal": "Panel Channel",
    "Protokoll-Kanal": "Log Channel",
    "Deine Pause ist vorbei. Bist du wieder einsatzbereit? Bitte bestätige mit „Ja“. Wenn du nicht innerhalb von {warning_minutes} Minuten reagierst, erhältst du automatisch eine Verwarnung.": "Your break has ended. Are you ready to resume? Please confirm with “Yes”. If you do not respond within {warning_minutes} minutes, you will receive an automatic warning.",
    "Warnung bei „Nein“ aktivieren": "Enable Warning for “No”",
    "Nach drei Warnungen wird die Schicht automatisch beendet.": "After three warnings, the shift will end automatically.",
    "Schicht-Panel erstellen und in Discord veröffentlichen": "Create Shift Panel and Publish to Discord",
    "Existing shift panels": "Existing Shift Panels",
    "Noch keine Schicht-Panels erstellt.": "No shift panels have been created yet.",
    "Server-Booster": "Server Boosters",
    "Konfiguriere die Nachricht bei einem neuen Boost und optional eine Booster-Rolle.": "Configure the message sent for a new boost and optionally assign a booster role.",
    "Booster-Rolle (optional)": "Booster Role (Optional)",
    "Boost-Nachricht": "Boost Message",
    "Platzhalter: {mention} für das Mitglied und {server} für den Servernamen.": "Placeholders: {mention} for the member and {server} for the server name.",
    "Quick Support ist ein eigenständiger Support-Kanal und unabhängig vom Ticket-Modul. Mitglieder schreiben direkt in den ausgewählten Kanal; die ausgewählte Support-Rolle wird benachrichtigt.": "Quick Support is a standalone support channel and is independent of the ticket module. Members write directly in the selected channel, and the selected support role is notified.",
    "Eigenständigen Support-Kanal konfigurieren": "Configure Standalone Support Channel",
    "Quick-Support-Kanal": "Quick Support Channel",
    "Wenn ein Mitglied im ausgewählten Kanal schreibt, wird die Support-Rolle höchstens einmal alle fünf Minuten pro Mitglied benachrichtigt. Ticket-Panels und Ticket-Einstellungen werden dafür nicht verwendet.": "When a member writes in the selected channel, the support role is notified no more than once every five minutes per member. Ticket panels and ticket settings are not used.",
    "Aktuelle Konfiguration": "Current Configuration",
    "KI-Assistent für diesen Server aktivieren": "Enable AI Assistant for This Server",
    "KI-Einstellungen speichern": "Save AI Settings",
    "Wissen manuell hinzufügen": "Add Knowledge Manually",
    "Wissen speichern": "Save Knowledge",
    "Eintrag löschen": "Delete Entry",
    "Noch keine Einträge vorhanden.": "No entries available yet.",
    "Zu Favoriten hinzufügen": "Add to Favorites",
    "Emoji-Auswahl öffnen": "Open Emoji Picker",
    "Geschlossene Tickets": "Closed Tickets",
    "Die letzten 12 geschlossenen Tickets auf einen Blick.": "The last 12 closed tickets at a glance.",
    "Neues Panel": "New Panel",
    "Panel-Einstellungen": "Panel Settings",
    "Bearbeite Titel, Description, Anfragearten, Ticket-Kategorie und Support role. Im Ticket können Teammitglieder private Notizen speichern; beim Schließen werden Transcript und Bearbeitungszeit protokolliert.": "Edit the title, description, request types, ticket category, and support role. Team members can save private notes in tickets; when a ticket is closed, the transcript and handling time are recorded.",
    "Neues Ticket-Panel erstellen": "Create New Ticket Panel",
    "Standard-Support-Rolle verwenden": "Use Default Support Role",
    "Keine Prioritätsrolle": "No Priority Role",
    "Ticket-Panel erstellen und veröffentlichen": "Create and Publish Ticket Panel",
    "Bestehende Ticket-Panels": "Existing Ticket Panels",
    "Jedes Panel lässt sich einzeln öffnen und bearbeiten.": "Each panel can be opened and edited individually.",
    "Ticket-Panel und seine Nachricht wirklich löschen?": "Are you sure you want to delete this ticket panel and its message?",

    "VERWALTUNG & SICHERUNG": "MANAGEMENT & BACKUPS",
    "Konfigurations-Backup": "Configuration Backup",
    "Backup wiederherstellen": "Restore Backup",
    "Backup herunterladen": "Download Backup",
    "JSON-Sicherungsdatei": "JSON backup file",
    "Achtung: Die aktuelle Serverkonfiguration wird ersetzt. Das globale Konfigurations- und Audit-Log anderer Server bleibt erhalten.": "Warning: The current server configuration will be replaced. Global configuration and audit logs for other servers will remain unchanged.",
    "Sicherung wiederherstellen": "Restore Backup",
    "Audit-Log öffnen": "Open Audit Log",
    "Zur Serververwaltung": "Back to Server Management",
    "Dashboard-Audit-Log": "Dashboard Audit Log",
    "Die letzten 200 gespeicherten Dashboard-Änderungen.": "The last 200 saved dashboard changes.",
    "Noch keine protokollierten Änderungen. Änderungen ab diesem Update werden gespeichert.": "No changes have been logged yet. Changes will be recorded from this update onward.",
    "SYSTEMDIAGNOSE": "SYSTEM DIAGNOSTICS",
    "Systemzustand": "System Status",
    "Prüft den aktuellen Bot-Prozess und die wichtigsten Berechtigungen auf diesem Server. Die Diagnose führt keine Änderungen durch.": "Checks the current bot process and the key permissions on this server. Diagnostics do not make any changes.",
    "Discord-Latenz": "Discord Latency",
    "Server des Bots": "Bot Servers",
    "Befehle erkannt": "Commands Detected",
    "Module erkannt": "Modules Detected",
    "Verbindungs- und Berechtigungschecks": "Connection and Permission Checks",
    "Hinweis: Discord-Berechtigungen können durch Kanal-Overrides eingeschränkt sein. Diese Übersicht ersetzt keinen Test in jedem einzelnen Kanal.": "Note: Discord permissions may be restricted by channel overrides. This overview does not replace testing each individual channel.",
    "Diagnose aktualisieren": "Refresh Diagnostics",
    "Statistiken": "Statistics",
    "Bot-Verbindung": "Bot Connection",
    "Der Bot ist bereit und mit Discord verbunden.": "The bot is ready and connected to Discord.",
    "Der Bot ist noch nicht bereit oder offline.": "The bot is not ready yet or is offline.",
    "Kanäle verwalten": "Manage Channels",
    "Für automatische Kanal-Setups erforderlich.": "Required for automatic channel setup.",
    "Rollen verwalten": "Manage Roles",
    "Für Rollen-Erstellung und Rollen-Zuweisung erforderlich.": "Required to create and assign roles.",
    "Nachrichten senden": "Send Messages",
    "Für Meldungen und Panel-Nachrichten erforderlich.": "Required for notifications and panel messages.",
    "Nachrichten einbetten": "Embed Links",
    "Für formatierte Panels und Ausweis-Einbettungen hilfreich.": "Useful for formatted panels and ID card embeds.",
    "Mitglieder anzeigen": "View Members",
    "Audit-Log-Rechte sind separat; dieser Check zeigt nur zusätzliche Verwaltungsrechte an.": "Audit Log permissions are separate; this check displays only additional management permissions.",
    "PRÜFEN": "CHECK",
    "Änderung": "Change",
    "Protokollierung aktiviert": "Logging enabled",
    "Protokollierung deaktiviert": "Logging disabled",
    "Backup-Funktionen sind ausschließlich für IronWolf-Web-Admins freigeschaltet.": "Backup features are available only to IronWolf website administrators.",
    "Es sind nur JSON-Sicherungsdateien erlaubt.": "Only JSON backup files are allowed.",
    "Die Sicherungsdatei darf höchstens 2 MB groß sein.": "The backup file cannot exceed 2 MB.",
    "Die Datei enthält kein gültiges UTF-8-JSON.": "The file does not contain valid UTF-8 JSON.",
    "Die Sicherung muss ein JSON-Objekt für einen einzelnen Server enthalten.": "The backup must contain a JSON object for a single server.",
    "Cursor-Größe": "Cursor size",
    "Roblox hat keinen gültigen Autorisierungscode zurückgegeben.": "Roblox did not return a valid authorization code.",
    "Der festgelegte Modul-Ankündigungskanal ist nicht verfügbar.": "The configured module announcement channel is unavailable.",
    "Discord konnte die Ankündigung nicht senden: ": "Discord could not send the announcement: ",
    "OAuth-Einrichtung": "OAuth Setup",
    "Discord OAuth2 fehlt": "Discord OAuth2 is missing",
    "Bitte konfiguriere ": "Please configure ",
    " in Railway. Der Redirect muss exakt auf ": " in Railway. The redirect URI must point exactly to ",
    "Anmeldung fehlgeschlagen": "Sign-in failed",
    "OAuth-Prüfung fehlgeschlagen": "OAuth verification failed",
    "Discord konnte nicht erreicht werden": "Could not reach Discord",
    "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.": "Security check failed. Please reload the page.",
    "Bitte einen gültigen Kanal und ein gültiges Intervall auswählen.": "Please select a valid channel and interval.",
    "Bitte einen gültigen Textkanal dieses Servers auswählen.": "Please select a valid text channel on this server.",
    "Die Nachricht muss zwischen 1 und 1800 Zeichen lang sein.": "The message must be between 1 and 1,800 characters.",
    "Bitte eine gültige Ausweisfarbe auswählen.": "Please select a valid ID card color.",
    "Es sind maximal 5 Ausweisfragen erlaubt.": "A maximum of five ID card questions is allowed.",
    "Ungültige Ausweisrolle.": "Invalid ID card role.",
    "Ungültige Teamrolle.": "Invalid team role.",
    "Ungültiger Prüfkanal.": "Invalid review channel.",
    "Ungültiger Ausweis-Ausgabekanal.": "Invalid ID card output channel.",
    "Für manuelle Prüfung bitte einen Prüfkanal und eine Teamrolle auswählen oder automatische Ausstellung aktivieren.": "For manual review, select a review channel and a team role, or enable automatic issuing.",
    "Bitte einen gültigen Textkanal für Geburtstagsgrüße auswählen.": "Please select a valid text channel for birthday greetings.",
    "Bitte einen gültigen Textkanal für den Eintragen-Button auswählen.": "Please select a valid text channel for the sign-up button.",
    "Bitte eine gültige Geburtstagsrolle auswählen.": "Please select a valid birthday role.",
    "Der Bot ist gerade nicht bereit. Einstellungen wurden gespeichert; der Button konnte noch nicht gesendet werden.": "The bot is not ready. Settings were saved, but the button could not be sent.",
    "Der ausgewählte Kanal ist kein Textkanal.": "The selected channel is not a text channel.",
    "Einstellungen wurden gespeichert, aber der Geburtstags-Button konnte nicht gesendet werden. Prüfe Bot-Rechte und Railway-Logs.": "Settings were saved, but the birthday button could not be sent. Check bot permissions and Railway logs.",
    "Ungültige Rolle ausgewählt.": "The selected role is invalid.",
    "Wähle zuerst einen Zielkanal aus und speichere die Einstellungen.": "Select a destination channel and save the settings first.",
    "Wähle mindestens eine Rolle aus, um die Teamliste zu senden.": "Select at least one role before sending the team list.",
    "Bitte wähle einen gültigen Textkanal.": "Please select a valid text channel.",
    "Bitte wähle nur gültige Rollen aus.": "Please select only valid roles.",
    "Die Nachricht darf höchstens 1800 Zeichen lang sein.": "The message cannot exceed 1,800 characters.",
    "Wähle zuerst einen Kanal für das Verifizierungs-Panel.": "Select a channel for the verification panel first.",
    "Der Discord-Bot ist gerade nicht verbunden. Bitte versuche es später erneut.": "The Discord bot is currently disconnected. Please try again later.",
    "Der ausgewählte Kanal ist nicht verfügbar.": "The selected channel is unavailable.",
    "Die Nachricht konnte nicht gesendet werden. Prüfe die Bot-Berechtigung „Nachrichten senden“ und „Links einbetten“.": "The message could not be sent. Check the bot's Send Messages and Embed Links permissions.",
    "Bitte einen gültigen Textkanal auswählen.": "Please select a valid text channel.",
    "Frage ": "Question ",
    ": Bitte gib eine Überschrift ein oder entferne die übrigen Angaben.": ": Please enter a heading or remove the remaining fields.",
    "Lege mindestens eine Frage für den Ausweis fest.": "Add at least one question for the ID card.",
    "Bitte wähle einen gültigen Kanal für fertige Ausweisbilder.": "Please select a valid channel for completed ID card images.",
    "Bitte wähle einen gültigen Kanal für das Ausweis-Panel.": "Please select a valid channel for the ID card panel.",
    "Der Discord-Bot ist gerade nicht verbunden. Die Fragen wurden gespeichert; bitte speichere erneut, sobald der Bot online ist.": "The Discord bot is currently disconnected. The questions were saved; save again once the bot is online.",
    "Die Fragen wurden gespeichert, aber das Panel konnte nicht gesendet werden. Prüfe die Bot-Rechte im gewählten Kanal und versuche erneut zu speichern.": "The questions were saved, but the panel could not be sent. Check the bot permissions in the selected channel and save again.",
    "Bitte einen gültigen Voice-Trigger auswählen.": "Please select a valid voice trigger.",
    "Bitte eine gültige Zielkategorie auswählen.": "Please select a valid destination category.",
    "Bitte füge zuerst den Notruf-Hamburg-Discord-Webhook ein.": "Please add the Notruf Hamburg Discord webhook first.",
    "Bitte füge eine gültige Discord-Webhook-URL ein.": "Please enter a valid Discord webhook URL.",
    "Bitte wähle den Zielkanal aus.": "Please select the destination channel.",
    "Der ausgewählte Kanal stimmt nicht mit dem Kanal überein, an den dieser Discord-Webhook gebunden ist. Wähle den zugehörigen Kanal.": "The selected channel does not match the channel linked to this Discord webhook. Select the linked channel.",
    "Bitte wähle für jede Log-Kategorie einen gültigen Textkanal.": "Please select a valid text channel for each log category.",
    "Wähle den gemeinsamen Log-Kanal aus.": "Select the shared log channel.",
    "Bitte eine ganze Zahl eingeben.": "Please enter a whole number.",
    "Bitte einen gültigen Invite-Tracker-Logkanal auswählen.": "Please select a valid invite tracker log channel.",
    "Ungültiger Kanal oder ungültige Kategorie ausgewählt.": "The selected channel or category is invalid.",
    "Ungültigen Sprachkanal ausgewählt.": "The selected voice channel is invalid.",
    "Änderungen konnten nicht gespeichert werden": "Changes could not be saved",
    "Die Einstellungen wurden zurückgesetzt. Prüfe die Railway-Logs nach": "The settings were rolled back. Check the Railway logs for",
    "Bitte wähle einen gültigen Honeypot-Textkanal.": "Please select a valid honeypot text channel.",
    "Die Honeypot-Nachricht muss zwischen 1 und 1900 Zeichen lang sein.": "The honeypot message must be between 1 and 1,900 characters.",
    "Dem Bot fehlen erforderliche Kanal- oder Moderationsrechte für die gewählte Aktion.": "The bot is missing the channel or moderation permissions required for the selected action.",
    "Honeypot-Nachricht konnte nicht veröffentlicht werden: ": "The honeypot message could not be published: ",
    "Du brauchst Administrator- oder Rollen-verwalten-Rechte.": "You need Administrator or Manage Roles permissions.",
    "Bitte eine gültige Rolle auswählen.": "Please select a valid role.",
    "Bitte gib eine Nachricht mit 1 bis 2000 Zeichen ein.": "Please enter a message between 1 and 2,000 characters.",
    "Der Bot benötigt „Rollen verwalten“ und seine höchste Rolle muss über der ausgewählten Rolle liegen.": "The bot needs Manage Roles, and its highest role must be above the selected role.",
    "Der Bot darf in diesem Kanal keine Nachricht senden oder darauf reagieren.": "The bot cannot send messages or react in this channel.",
    "Nachricht oder Emoji konnte nicht verarbeitet werden: ": "The message or emoji could not be processed: ",
    "Bitte wähle einen gültigen Kanal für eingehendes Feedback.": "Please select a valid channel for incoming feedback.",
    "Bitte wähle einen gültigen Kanal für das Feedback-Panel.": "Please select a valid channel for the feedback panel.",
    "Der Bot benötigt in beiden Feedback-Kanälen die Rechte „Nachrichten senden“ und „Links einbetten“.": "The bot needs Send Messages and Embed Links permissions in both feedback channels.",
    "Der Bot benötigt die Discord-Berechtigung „Rollen verwalten“.": "The bot needs the Discord Manage Roles permission.",
    "Bitte gib einen Namen für die neue Rolle ein.": "Please enter a name for the new role.",
    "Bitte wähle eine gültige Role color.": "Please select a valid role color.",
    "Die Rolle konnte nicht erstellt werden. Prüfe Bot-Rechte und die Rollenposition in Discord.": "The role could not be created. Check bot permissions and role hierarchy in Discord.",
    "Diese Rolle ist nicht als geschützt eingetragen.": "This role is not registered as protected.",
    "Ungültige geschützte Rolle ausgewählt.": "The selected protected role is invalid.",
    "Ungültige geschützte Person ausgewählt. Falls sie fehlt, muss der Bot die Mitgliederliste laden können.": "The selected protected member is invalid. If the member is missing, the bot must be able to load the member list.",
    "Du kannst maximal 10 Rollen gleichzeitig vor Pings schützen.": "You can protect a maximum of 10 roles from pings at once.",
    "Bitte für alle Felder gültige HEX-Farben auswählen.": "Please select valid HEX colors for all fields.",
    "Bitte einen gültigen Kanal auswählen.": "Please select a valid channel.",
    "Bitte einen Textkanal auswählen.": "Please select a text channel.",
    "Der Bot darf in diesem Kanal keine Nachrichten senden.": "The bot cannot send messages in this channel.",
    "Bitte eine gültige Embed-Farbe auswählen.": "Please select a valid embed color.",
    "Die Nachricht darf höchstens 2000 Zeichen haben.": "The message cannot exceed 2,000 characters.",
    "Bitte gib Nachrichtentext oder Embed-Inhalt ein.": "Please enter message text or embed content.",
    "Pro Nachricht sind maximal 5 Buttons erlaubt.": "A maximum of five buttons is allowed per message.",
    "Bitte wähle eine gültige, normale Discord-Rolle aus.": "Please select a valid, regular Discord role.",
    "Diese Rolle liegt über der höchsten Bot-Rolle. Verschiebe die Bot-Rolle in den Servereinstellungen höher.": "This role is above the bot's highest role. Move the bot role higher in the server settings.",
    "Die Bot-Nachricht konnte nicht gesendet werden. Prüfe Bot-Rechte und Railway-Logs.": "The bot message could not be sent. Check bot permissions and Railway logs.",
    "Bitte wähle einen gültigen Log-Kanal.": "Please select a valid log channel.",
    "Du kannst höchstens 50 überwachte Kanäle auswählen.": "You can select a maximum of 50 monitored channels.",
    "Zum Wiederherstellen brauchst du Administrator- oder Server-verwalten-Rechte.": "You need Administrator or Manage Server permissions to restore a backup.",
    "Type RESTORE to explicitly confirm the import.": "Type RESTORE to explicitly confirm the import.",
    "Bitte wähle eine zuvor exportierte JSON-Sicherungsdatei.": "Please select a previously exported JSON backup file.",
    "Die Sicherungsdatei enthält keine wiederherstellbaren Einstellungen.": "The backup file contains no restorable settings.",
    "Sicherheits-Backup fehlgeschlagen. Die bestehende Konfiguration wurde nicht verändert.": "Security backup failed. The existing configuration was not changed.",
    "Bitte für jede Statistik einen gültigen Sprachkanal auswählen.": "Please select a valid voice channel for each statistic.",
    "Jede Statistik benötigt einen eigenen Sprachkanal. Bitte doppelte Auswahl korrigieren.": "Each statistic needs its own voice channel. Please remove duplicate selections.",
    "Bitte gültige Textkanäle für Panel und Protokoll auswählen.": "Please select valid text channels for the panel and log.",
    "Das Schicht-Modul ist noch nicht geladen. Bitte versuche es später erneut.": "The shift module is not loaded yet. Please try again later.",
    "Schicht-Panel nicht gefunden.": "Shift panel not found.",
    "Die Nachricht darf nicht leer sein und maximal 1500 Zeichen enthalten.": "The message cannot be empty and must contain no more than 1,500 characters.",
    "Das Panel hat noch aktive Schichten. Beende diese zuerst.": "The panel still has active shifts. End them first.",
    "Bitte wähle für Counting und jedes Spiel einen eigenen Kanal.": "Please select a separate channel for counting and each game.",
    "Bitte einen gültigen Kanal und eine Verifizierungsrolle auswählen.": "Please select a valid channel and verification role.",
    "Ungültiger Verifizierungskanal oder ungültige Rolle.": "The verification channel or role is invalid.",
    "Die Bot-Rolle muss über der Verifizierungsrolle stehen.": "The bot role must be above the verification role.",
    "Die Bot-Rolle muss über der zu entfernenden Rolle stehen.": "The bot role must be above the role being removed.",
    "Die zu vergebende und die zu entfernende Rolle müssen unterschiedlich sein.": "The role to assign and the role to remove must be different.",
    "Ungültiger Verifizierungsmodus.": "Invalid verification mode.",
    "Bitte wähle eine gültige Rolle.": "Please select a valid role.",
    "Ungültige Kanal- oder Rollen-ID.": "Invalid channel or role ID.",
    "Bitte wähle einen gültigen Quick-Support-Textkanal.": "Please select a valid Quick Support text channel.",
    "Bitte wähle eine gültige Support-Rolle für Quick Support.": "Please select a valid support role for Quick Support.",
    "Bitte wähle eine gültige Support-Rolle.": "Please select a valid support role.",
    "Bitte wähle eine gültige Ticket-Kategorie.": "Please select a valid ticket category.",
    "Bitte ein Bild im PNG-, JPG-, GIF- oder WEBP-Format hochladen.": "Please upload an image in PNG, JPG, GIF, or WEBP format.",
    "Bitte gib einen Button-Namen mit 1 bis 80 Zeichen ein.": "Please enter a button name between 1 and 80 characters.",
    "Bitte eine gültige Auswahl treffen.": "Please make a valid selection.",
    "Bitte gib einen Titel ein (max. 256 Zeichen) und halte die Description unter 4000 Zeichen.": "Please enter a title (max. 256 characters) and keep the description under 4,000 characters.",
    "Bitte gib mindestens eine Frage ein; jede Frage darf maximal 200 Zeichen lang sein.": "Please enter at least one question; each question can contain up to 200 characters.",
    "Das Bewerbungssystem ist gerade nicht verfügbar. Bitte prüfe die Railway-Logs.": "The application system is currently unavailable. Please check the Railway logs.",
    "Ungültige Kanal- oder Mitglieder-ID.": "Invalid channel or member ID.",
    "Server öffnen": "Open server",
# Keep these deterministic: no external translation provider is used at request time.
DASHBOARD_TRANSLATIONS["en"].update({
    "Steam-Verknüpfung fehlgeschlagen": "Steam connection failed",
    "Steam-Anmeldung konnte nicht bestätigt werden": "Steam sign-in could not be verified",
    "Die Rückgabe von Steam war ungültig. Bitte starte den Vorgang erneut über Discord.": "The response from Steam was invalid. Please restart the process through Discord.",
    "Steam ist gerade nicht erreichbar": "Steam is currently unavailable",
    "Die Bestätigung konnte nicht geprüft werden. Bitte starte den Vorgang erneut über Discord.": "The confirmation could not be checked. Please restart the process through Discord.",
    "Steam-Anmeldung ungültig": "Invalid Steam sign-in",
    "Steam konnte die Anmeldung nicht bestätigen. Bitte starte den Vorgang erneut über Discord.": "Steam could not verify the sign-in. Please restart the process through Discord.",
    "Steam erfolgreich verknüpft": "Steam account connected",
    "✅ Steam erfolgreich verknüpft": "✅ Steam account connected",
    "Dein Discord-Konto ist bereits mit einem anderen Steam-Konto verknüpft. Bitte wende dich an die Serveradministration.": "Your Discord account is already linked to another Steam account. Contact the server administrators.",
    "Die Verifizierungsrolle ist korrekt. Der Nickname war bereits passend oder die Nickname-Automatik ist deaktiviert.": "The verification role is correct. The nickname was already correct or automatic nicknames are disabled.",
    "Das Steam-Konto ist gespeichert. Im Dashboard ist für diesen Server noch keine Verifizierungsrolle ausgewählt.": "The Steam account is saved. No verification role has been selected for this server in the dashboard yet.",
    "Roblox-Verknüpfung fehlgeschlagen": "Roblox connection failed",
    "Roblox-Anmeldung konnte nicht bestätigt werden": "Roblox sign-in could not be verified",
    "Prüfe die OAuth-App und die exakt eingetragene Redirect-URI. Bitte starte den Vorgang erneut.": "Check the OAuth app and the exact redirect URI. Please restart the process.",
    "Roblox erfolgreich verknüpft": "Roblox account connected",
    "✅ Roblox erfolgreich verknüpft": "✅ Roblox account connected",
    "Dein Discord-Konto ist bereits mit einem anderen Roblox-Konto verknüpft. Bitte wende dich an die Serveradministration.": "Your Discord account is already linked to another Roblox account. Contact the server administrators.",
    "Bitte versuche es später erneut oder kontaktiere das Serverteam.": "Please try again later or contact the server team.",
    "Dein Server. Deine Regeln.": "Your server. Your rules.",
    "Serverübersicht für Admins": "Admin Server Overview",
    "Admin · Serverübersicht": "Admin · Server Overview",
    "🐺 Admin · Serverübersicht": "🐺 Admin · Server Overview",
    "🐺 Serverübersicht": "🐺 Server Overview",
    "Serverübersicht": "Server Overview",
    "Alle Discord-Server, auf denen IronWolf aktuell Mitglied ist.": "All Discord servers IronWolf is currently a member of.",
    "Der Bot ist aktuell mit keinem Server verbunden oder die Serverliste ist noch nicht verfügbar.": "The bot is not currently connected to any server, or the server list is not available yet.",
    "Keine Einladung möglich · Rechte fehlen": "Invite unavailable · Missing permissions",
    "Server-ID:": "Server ID:",
    "Mitglieder": "Members",
    "Server insgesamt": "Total servers",
    "Einladungslinks werden nur erstellt, wenn IronWolf im jeweiligen Server die Berechtigung „Einladungen erstellen“ besitzt. Die Links laufen nicht automatisch ab.": "Invite links are created only when IronWolf has permission to create invites on that server. Links do not expire automatically.",
    "IronWolf ist derzeit auf keinem Discord-Server.": "IronWolf is not currently on any Discord server.",
    "ADMIN BEREICH": "ADMIN AREA",
    "Bitte Titel und Ankündigung ausfüllen.": "Please enter a title and announcement.",
    "Die gespeicherte Discord-Nachricht hat keine gültigen IDs.": "The saved Discord message does not contain valid IDs.",
    "Discord-Nachricht konnte nicht bearbeitet werden: ": "Could not edit the Discord message: ",
    "Discord-Nachricht wurde bearbeitet, aber die Dashboard-Daten konnten nicht gespeichert werden.": "The Discord message was edited, but the dashboard data could not be saved.",
    "Bitte Titel und Beschreibung ausfüllen.": "Please enter a title and description.",
    "IronWolf benötigt „Nachrichten senden“ und „Links einbetten“ im Ankündigungskanal.": "IronWolf needs Send Messages and Embed Links permissions in the announcement channel.",
    "Keines der ausgewählten Module konnte vollständig veröffentlicht werden. Bitte Discord-Berechtigungen und Entwürfe prüfen.": "None of the selected modules could be fully published. Check Discord permissions and the drafts.",
    "Bitte Titel und Kurzbeschreibung angeben.": "Please enter a title and short description.",
    "IronWolf benötigt „Nachrichten senden“ und „Links einbetten“ in diesem Kanal.": "IronWolf needs Send Messages and Embed Links permissions in this channel.",
    "Discord begrenzt gerade Anfragen. Bitte warte kurz und lade die Seite erneut.": "Discord is currently rate-limiting requests. Wait a moment and reload the page.",
    "Discord ist momentan nicht erreichbar. Bitte versuche es später erneut.": "Discord is currently unavailable. Please try again later.",
    "Bitte versuche es später erneut.": "Please try again later.",
    "Bitte versuche die Anmeldung erneut.": "Please try signing in again.",
    "Rolle oder Kanal suchen…": "Search roles or channels…",
    "Keine Einträge vorhanden.": "No entries available.",
    "Die Einstellungen wurden zurückgesetzt. Prüfe die Railway-Logs nach": "The settings were reset. Check the Railway logs for",
    "Ungültige Rolle ausgewählt.": "The selected role is invalid.",
    "Bitte einen gültigen Textkanal für die Teamliste auswählen.": "Please select a valid text channel for the team list.",
    "Wähle zuerst einen Zielkanal aus und speichere die Einstellungen.": "Select a destination channel and save the settings first.",
    "Wähle mindestens eine Rolle aus, um die Teamliste zu senden.": "Select at least one role before sending the team list.",
    "Aktuell wurden keine Mitglieder mit den ausgewählten Rollen gefunden.": "No members were found with the selected roles.",
    "Gelöschte Rolle": "Deleted role",
    "Gelöschter Kanal": "Deleted channel",
    "Ausweis-Einstellungen gespeichert.": "ID card settings saved.",
    "Keine Rolle vergeben": "No role assigned",
    "Kein zusätzlicher Kanal": "No additional channel",
    "Kanal für Ausweisanträge / Teamprüfung": "Channel for ID card applications / team review",
    "Optionaler Kanal für fertige Ausweise": "Optional channel for completed ID cards",
    "Server-Beitrittsdatum anzeigen": "Show server join date",
    "Ausweissystem speichern": "Save ID card system",
    "Der Ausweis ist ein digitaler Server-Ausweis, kein amtlicher Identitätsnachweis. Der Bot benötigt passende Rollen- und Kanalrechte.": "This is a digital server ID card, not an official identity document. The bot needs the appropriate role and channel permissions.",
    "Geburtstags-Einstellungen": "Birthday settings",
    "Kanal auswählen": "Select channel",
    "Kanal für automatische Geburtstagsgrüße": "Channel for automatic birthday greetings",
    "Noch keine Geburtstage gespeichert. Mitglieder können den Button unten verwenden oder /geburtstag nutzen.": "No birthdays have been saved yet. Members can use the button below or the /birthday command.",
    "Teamliste erstellen": "Create team list",
    "Einstellungen speichern": "Save settings",
    "Teamliste-Einstellungen gespeichert.": "Team list settings saved.",
    "Wähle oben mindestens eine Rolle aus und speichere die Auswahl, um die Vorschau zu sehen.": "Select at least one role above and save your selection to view the preview.",
    "Mitglied(er) mit ausgewählten Rollen gefunden.": "member(s) found with the selected roles.",
    "Ausgewählte Rolle(n)": "Selected role(s)",
    "Kein Mitglied besitzt aktuell eine der ausgewählten Rollen.": "No members currently have any of the selected roles.",
    "Die Mitgliederliste konnte nicht geladen werden. Prüfe, ob der Bot online ist und der privilegierte „Server Members Intent“ im Discord Developer Portal aktiviert ist.": "The member list could not be loaded. Check that the bot is online and the privileged Server Members Intent is enabled in the Discord Developer Portal.",
    "Kanal für die Teamliste": "Team list channel",
    "Zurück zur Teamliste": "Back to team list",
    "Die Verifizierungs-Nachricht wurde in den ausgewählten Kanal gesendet.": "The verification message was sent to the selected channel.",
    "Welcome-Kanal": "Welcome channel",
    "Goodbye-Kanal": "Goodbye channel",
    "Welcome-Einstellungen speichern": "Save welcome settings",
    "Temporary-Voice-Einstellungen speichern": "Save temporary voice settings",
    "Ungültige Level-Rolle für Level": "Invalid level role for level",
    "Bitte einen gültigen Invite-Tracker-Logkanal auswählen.": "Please select a valid invite tracker log channel.",
    "Speichern fehlgeschlagen": "Save failed",
    "Die Nachricht darf höchstens 1800 Zeichen lang sein.": "The message cannot exceed 1,800 characters.",
    "Bitte wähle einen gültigen Textkanal.": "Please select a valid text channel.",
    "Bitte wähle nur gültige Rollen aus.": "Please select only valid roles.",
    "Bitte eine gültige Geburtstagsrolle auswählen.": "Please select a valid birthday role.",
    "Bitte einen gültigen Textkanal für Geburtstagsgrüße auswählen.": "Please select a valid text channel for birthday greetings.",
    "Bitte einen gültigen Textkanal für den Eintragen-Button auswählen.": "Please select a valid text channel for the sign-up button.",
    "Einstellungen gespeichert.": "Settings saved.",
    "Die Nachricht konnte nicht gesendet werden.": "The message could not be sent.",
    "Der ausgewählte Kanal ist nicht verfügbar.": "The selected channel is unavailable.",
    "Kanal für automatische Geburtstagsgrüße auswählen": "Select a channel for automatic birthday greetings",
    "Server-Einstellungen": "Server settings",
    "Servermodule": "Server modules",
    "Allgemeine Einstellungen": "General settings",
    "Zur Serverübersicht": "Back to server overview",
    "Die Anmeldung erfolgt über Discord. Du kannst nur Server verwalten, auf denen du „Server verwalten“ oder Administrator-Rechte besitzt und auf denen der Bot online ist.": "Sign in through Discord. You can manage only servers where you have Manage Server or Administrator permissions and the bot is online.",
    "Alle Discord-Server, auf denen IronWolf aktuell Mitglied ist.": "All Discord servers IronWolf is currently a member of.",
    "Der Bot ist gerade nicht mit Discord verbunden. Bitte lade die Seite später neu.": "The bot is currently disconnected from Discord. Please reload the page later.",
    "IronWolf ist gerade nicht mit Discord verbunden. Bitte lade die Seite später neu.": "IronWolf is currently disconnected from Discord. Please reload the page later.",
    "Bitte Titel und Beschreibung angeben.": "Please enter a title and description.",
    "Die Rolle konnte nicht erstellt werden. Prüfe die Bot-Berechtigungen.": "The role could not be created. Check the bot permissions.",
    "Die Rolle wurde erfolgreich erstellt.": "The role was created successfully.",
    "Die Rolle wurde erfolgreich gelöscht.": "The role was deleted successfully.",
    "Die Nachricht wurde erfolgreich gesendet.": "The message was sent successfully.",
    "Die Einstellungen konnten nicht gespeichert werden.": "The settings could not be saved.",
    "Änderungen wurden erfolgreich gespeichert.": "Changes were saved successfully.",
    "Bitte prüfe deine Eingaben.": "Please check your input.",
    "Ungültige Eingabe.": "Invalid input.",
    "Keine Daten verfügbar.": "No data available.",
    "Noch keine Daten vorhanden.": "No data available yet.",
    "Keine Ergebnisse gefunden.": "No results found.",
    "Noch keine Ergebnisse vorhanden.": "No results available yet.",
    "Wähle eine Option aus.": "Select an option.",
    "Bitte wähle eine Option aus.": "Please select an option.",
    "Aktion erfolgreich abgeschlossen.": "Action completed successfully.",
    "Vorgang erfolgreich abgeschlossen.": "Process completed successfully.",
    "Aktion fehlgeschlagen.": "Action failed.",
    "Vorgang fehlgeschlagen.": "Process failed.",
    "Wird geladen…": "Loading…",
    "Bitte warten…": "Please wait…",
    "Zurück": "Back",
    "Weiter": "Next",
    "Abbrechen": "Cancel",
    "Schließen": "Close",
    "Aktualisieren": "Refresh",
    "Suchen": "Search",
    "Filter": "Filter",
    "Alle": "All",
    "Aktiv": "Active",
    "Inaktiv": "Inactive",
    "Aktiviert": "Enabled",
    "Deaktiviert": "Disabled",
    "Optional": "Optional",
    "Erforderlich": "Required",
    "Nicht verfügbar": "Unavailable",
    "Nicht konfiguriert": "Not configured",
    "Noch nicht konfiguriert": "Not configured yet",
    "Keine Auswahl": "No selection",
    "Keine Rolle ausgewählt": "No role selected",
    "Kein Kanal ausgewählt": "No channel selected",
    "Bitte auswählen": "Please select",
    "Jetzt speichern": "Save now",
    "Änderungen speichern": "Save changes",
    "Einstellungen zurücksetzen": "Reset settings",
    "Zurücksetzen": "Reset",
    "Erstellen": "Create",
    "Bearbeiten": "Edit",
    "Entfernen": "Remove",
    "Hinzufügen": "Add",
    "Löschen": "Delete",
    "Anzeigen": "View",
    "Auswählen": "Select",
    "Prüfen": "Check",
    "Übernehmen": "Apply",
    "Nachricht senden": "Send message",
    "Nachricht bearbeiten": "Edit message",
})

# Build a complete local German-to-English catalogue from both legacy maps.
# Dashboard rendering stays deterministic and never depends on external translation APIs.
_DASHBOARD_ENGLISH_MAP = dict(DASHBOARD_TRANSLATIONS.get("en", {}))
_DASHBOARD_ENGLISH_MAP.update({
    translated: source
    for source, translated in DASHBOARD_TRANSLATIONS.get("de", {}).items()
    if translated and translated != source
})
_DASHBOARD_ENGLISH_TRANSLATIONS = tuple(
    sorted(_DASHBOARD_ENGLISH_MAP.items(), key=lambda item: len(item[0]), reverse=True)
)

@lru_cache(maxsize=8192)
def _translate_dashboard_text(value, language):
    if not value or not value.strip():
        return value
    try:
        from deep_translator import GoogleTranslator
        return GoogleTranslator(source="auto", target=language).translate(value)
    except Exception as exc:
        print(f"[I18N] Dashboard translation unavailable ({type(exc).__name__}); trying fallback provider.", flush=True)
        try:
            from deep_translator import MyMemoryTranslator
            result = MyMemoryTranslator(source="auto", target=language).translate(value)
            return result if isinstance(result, str) and result.strip() else value
        except Exception as fallback_exc:
            print(f"[I18N] Dashboard fallback failed ({type(fallback_exc).__name__}); showing source text.", flush=True)
            return value


@lru_cache(maxsize=512)
def _translate_dashboard_batch_cached(values, language):
    """Cache completed page batches and retry small groups to avoid provider rate limits."""
    from deep_translator import GoogleTranslator
    from deep_translator import MyMemoryTranslator
    translated = []
    for offset in range(0, len(values), 5):
        chunk = list(values[offset:offset + 5])
        results = None
        last_error = None
        for attempt in range(3):
            try:
                results = GoogleTranslator(source="auto", target=language).translate_batch(chunk)
                if not isinstance(results, list) or len(results) != len(chunk):
                    raise ValueError("Unexpected translation batch response")
                break
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep((1, 3)[attempt])
        if isinstance(results, list) and len(results) == len(chunk):
            translated.extend(
                result if isinstance(result, str) and result.strip() else original
                for original, result in zip(chunk, results)
            )
            continue
        print(f"[I18N] Dashboard batch failed ({type(last_error).__name__ if last_error else 'UnknownError'}); trying fallback provider.", flush=True)
        fallback = MyMemoryTranslator(source="auto", target=language)
        for original in chunk:
            try:
                result = fallback.translate(original)
                translated.append(result if isinstance(result, str) and result.strip() else original)
            except Exception as exc:
                print(f"[I18N] Dashboard fallback failed ({type(exc).__name__}); preserving one text node.", flush=True)
                translated.append(original)
            time.sleep(0.35)
    return tuple(translated)


def _translate_dashboard_batch(values, language):
    """Translate visible text in small cached batches with retry and provider fallback."""
    if not values:
        return values
    try:
        return list(_translate_dashboard_batch_cached(tuple(values), language))
    except Exception as exc:
        print(f"[I18N] Dashboard translation unavailable ({type(exc).__name__}); showing source text.", flush=True)
        return values


class _DashboardTextTranslator(HTMLParser):
    """Translate visible HTML text only; never alter tags, attributes, scripts or styles."""
    def __init__(self, language):
        super().__init__(convert_charrefs=False)
        self.language = language
        self.parts = []
        self.text_indexes = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style", "code", "pre", "textarea"}:
            self.skip_depth += 1
        self.parts.append(self.get_starttag_text())

    def handle_startendtag(self, tag, attrs):
        self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        self.parts.append(f"</{tag}>")
        if tag.lower() in {"script", "style", "code", "pre", "textarea"} and self.skip_depth:
            self.skip_depth -= 1

    def handle_data(self, data):
        if self.skip_depth or not data.strip():
            self.parts.append(data)
        else:
            self.text_indexes.append(len(self.parts))
            self.parts.append(data)

    def translate(self):
        if self.text_indexes:
            values = [self.parts[index] for index in self.text_indexes]
            try:
                translated = _translate_dashboard_batch(values, self.language)
                for index, value in zip(self.text_indexes, translated):
                    self.parts[index] = value
            except Exception as exc:
                print(f"[I18N] Dashboard batch translator unavailable ({type(exc).__name__}); showing source text.", flush=True)
        return "".join(self.parts)

    def feed_and_translate(self, value):
        self.feed(value)
        return self.translate()

    def handle_entityref(self, name):
        self.parts.append(f"&{name};")

    def handle_charref(self, name):
        self.parts.append(f"&#{name};")


# German dashboard labels: reverse the existing English catalogue where possible.
_DASHBOARD_GERMAN_TRANSLATIONS = tuple(
    sorted(
        ((translated, source) for source, translated in DASHBOARD_TRANSLATIONS.get("de", {}).items()
         if translated and translated != source),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

def _translate_dashboard(value, language):
    if not value:
        return value
    if language == "en":
        # Apply local, deterministic phrase replacements for legacy German labels.
        for source, translated in _DASHBOARD_ENGLISH_TRANSLATIONS:
            # Match whole words/phrases only; avoid corrupting German compounds such as
            # "Mitglieder" when translating the standalone label "Mitglied".
            value = re.sub(
                r"(?<!\w)" + re.escape(source) + r"(?!\w)",
                lambda _match, replacement=translated: replacement,
                value,
            )
        return value
    if language == "de":
        # Prefer exact local translations, then translate remaining visible HTML text
        # nodes through the cached batch translator. HTML tags, attributes and scripts
        # are preserved by _DashboardTextTranslator.
        for source, translated in _DASHBOARD_GERMAN_TRANSLATIONS:
            value = value.replace(source, translated)
        return _DashboardTextTranslator("de").translate() if not _DASHBOARD_GERMAN_TRANSLATIONS else _translate_german_html(value)
    return value


def _translate_german_html(value):
    return _DashboardTextTranslator("de").feed_and_translate(value)


def _dashboard_language():
    """The web dashboard is English-only; bot message language is configured separately."""
    return "en"


def _render(title, body, status=200):
    language = _dashboard_language()
    team_only_page = request.path.startswith("/team-management/") or request.path.endswith("/team-management")
    body = ("" if team_only_page else _module_navigation()) + body
    current_path = html.escape(request.path + (("?" + request.query_string.decode("utf-8", "ignore")) if request.query_string else ""), quote=True)
    # Server pages follow the language selected for that Discord server.
    rendered_page = _translate_dashboard(_page(title, body), language)
    rendered_page = re.sub(r'<html lang="[^"]*">', f'<html lang="{language}">', rendered_page, count=1)
    response = make_response(rendered_page, status)
    response.headers["Content-Language"] = language
    response.headers["Vary"] = "Accept-Language, Cookie"
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response



@app.route("/admin/website-statistics")
def website_statistics():
    if str(session.get("user_id", "")) != "1493110334280564807":
        abort(403)
    with sqlite3.connect(str(data_path("website_page_views.sqlite3")), timeout=10) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS page_views (day TEXT NOT NULL, path TEXT NOT NULL, views INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,path))")
        total = conn.execute("SELECT COALESCE(SUM(views),0) FROM page_views").fetchone()[0]
        today = conn.execute("SELECT COALESCE(SUM(views),0) FROM page_views WHERE day=date('now')").fetchone()[0]
        daily = conn.execute("SELECT day,SUM(views) FROM page_views GROUP BY day ORDER BY day DESC LIMIT 30").fetchall()
        pages = conn.execute("SELECT path,SUM(views) FROM page_views GROUP BY path ORDER BY SUM(views) DESC LIMIT 20").fetchall()
        conn.execute("""CREATE TABLE IF NOT EXISTS website_visitor_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            visited_at TEXT NOT NULL,
            discord_name TEXT NOT NULL,
            path TEXT NOT NULL
        )""")
        visitors = conn.execute("SELECT discord_name,visited_at,path FROM website_visitor_events ORDER BY id DESC LIMIT 200").fetchall()
    visitor_rows = "".join(
        "<tr><td>" + html.escape(str(name)) + "</td><td>" + html.escape(str(stamp).replace("T", " ") + " UTC") + "</td><td>" + html.escape(str(path)) + "</td></tr>"
        for name,stamp,path in visitors
    )
    daily_rows = "".join("<tr><td>" + html.escape(str(day)) + "</td><td>" + str(int(count)) + "</td></tr>" for day,count in daily)
    page_rows = "".join("<tr><td>" + html.escape(str(path)) + "</td><td>" + str(int(count)) + "</td></tr>" for path,count in pages)
    body = (
        '<section class="card"><h1>📊 Website Statistics</h1>'
        '<div class="dashboard-metrics"><div class="dashboard-metric"><strong>' + str(int(total)) + '</strong><span>Total page views</span></div>'
        '<div class="dashboard-metric"><strong>' + str(int(today)) + '</strong><span>Today (UTC)</span></div></div>'
        '<h2>Last 30 days</h2><table><tr><th>Date (UTC)</th><th>Page views</th></tr>'
        + (daily_rows or '<tr><td colspan="2">No data yet</td></tr>') + '</table>'
        '<h2>Most visited pages</h2><table><tr><th>Page</th><th>Views</th></tr>'
        + (page_rows or '<tr><td colspan="2">No data yet</td></tr>') + '</table>'
        '<h2>Recent signed-in visitors</h2><table><tr><th>Discord name</th><th>Date &amp; time</th><th>Page</th></tr>'
        + (visitor_rows or '<tr><td colspan="3">No signed-in visits recorded yet</td></tr>') + '</table>'
        '<p class="muted">Named visit records are created only for users signed in with Discord. Visitors who are not signed in are not identified. Times are UTC.</p></section>'
    )
    return _render("Website Statistics", body)


@app.route("/admin/system-modules")
def admin_system_modules():
    """Private overview of every Discord server currently using IronWolf."""
    if str(session.get("user_id", "")) != "1493110334280564807":
        abort(403)
    if not _bot or not _bot.is_ready():
        return _render("IronWolf · Admin Serverübersicht",
            '<section class="card"><h1>🐺 Admin · Serverübersicht</h1>'
            '<p>IronWolf ist gerade nicht mit Discord verbunden. Bitte lade die Seite später neu.</p></section>')

    guilds = sorted(list(_bot.guilds), key=lambda item: item.name.casefold())
    invite_cache = getattr(admin_system_modules, "_invite_cache", {})
    setattr(admin_system_modules, "_invite_cache", invite_cache)

    async def invite_for(guild):
        cached = invite_cache.get(str(guild.id))
        if cached:
            return cached
        me = guild.me
        if me is None and _bot.user:
            try:
                me = await guild.fetch_member(_bot.user.id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                me = None
        if me is None:
            return guild.vanity_url
        channels = list(guild.text_channels)
        if guild.system_channel in channels:
            channels.remove(guild.system_channel)
            channels.insert(0, guild.system_channel)
        for channel in channels:
            try:
                if not channel.permissions_for(me).create_instant_invite:
                    continue
                invite = await channel.create_invite(
                    max_age=0,
                    max_uses=0,
                    unique=True,
                    reason="IronWolf Admin Serverübersicht",
                )
                invite_cache[str(guild.id)] = invite.url
                return invite.url
            except (discord.Forbidden, discord.HTTPException):
                continue
        return guild.vanity_url

    async def collect_invites():
        return await asyncio.gather(*(invite_for(guild) for guild in guilds), return_exceptions=True)

    try:
        future = asyncio.run_coroutine_threadsafe(collect_invites(), _bot.loop)
        invite_results = future.result(timeout=45)
    except Exception:
        invite_results = [None] * len(guilds)

    rows = []
    total_members = 0
    for guild, invite_result in zip(guilds, invite_results):
        count = int(getattr(guild, "member_count", 0) or 0)
        total_members += count
        invite_url = invite_result if isinstance(invite_result, str) else None
        icon_url = guild.icon.url if guild.icon else ""
        icon_html = ('<img class="server-icon" src="' + html.escape(icon_url, quote=True) + '" alt="">') if icon_url else '<span class="server-icon server-icon-fallback">🐺</span>'
        invite_html = ('<a class="invite-link" href="' + html.escape(invite_url, quote=True) + '" target="_blank" rel="noopener noreferrer">Einladungslink öffnen ↗</a>'
                       if invite_url else '<span class="invite-unavailable">Keine Einladung möglich · Rechte fehlen</span>')
        rows.append(
            '<article class="server-row"><div class="server-identity">' + icon_html
            + '<div><strong>' + html.escape(guild.name) + '</strong><small>Server-ID: ' + str(guild.id) + '</small></div></div>'
            + '<div class="server-members"><strong>' + (format(count, ",").replace(",", ".") if count else "—") + '</strong><small>Mitglieder</small></div>'
            + '<div class="server-invite">' + invite_html + '</div></article>'
        )

    body = (
        '<section class="card admin-server-overview">'
        '<div class="overview-hero"><span>IRONWOLF · ADMIN BEREICH</span><h1>🐺 Serverübersicht</h1>'
        '<p>Alle Discord-Server, auf denen IronWolf aktuell installiert ist.</p></div>'
        '<div class="overview-stats"><div><strong>' + str(len(guilds)) + '</strong><span>Server insgesamt</span></div>'
        '<div><strong>' + (format(total_members, ",").replace(",", ".") if total_members else "0") + '</strong><span>Mitglieder insgesamt</span></div></div>'
        '<div class="server-list">' + (''.join(rows) if rows else '<p>IronWolf ist derzeit auf keinem Discord-Server.</p>') + '</div>'
        '<p class="overview-note">Einladungslinks werden nur erstellt, wenn IronWolf im jeweiligen Server die Berechtigung „Einladungen erstellen“ besitzt. Die Links laufen nicht automatisch ab.</p>'
        '<style>'
        '.admin-server-overview{max-width:1100px;margin:24px auto;padding:clamp(18px,3vw,32px)}'
        '.overview-hero{padding:24px;border:1px solid var(--border);border-radius:18px;background:linear-gradient(130deg,rgba(65,125,190,.18),rgba(70,170,145,.08));margin-bottom:20px}'
        '.overview-hero>span{font-size:11px;letter-spacing:.16em;font-weight:800;color:var(--accent)}'
        '.overview-hero h1{font-size:clamp(26px,4vw,36px);margin:7px 0}.overview-hero p,.overview-note{color:var(--muted)}'
        '.overview-stats{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:18px 0 22px}'
        '.overview-stats>div{padding:16px;border:1px solid var(--border);border-radius:14px;background:var(--surface,rgba(127,127,127,.04))}'
        '.overview-stats strong,.overview-stats span{display:block}.overview-stats strong{font-size:27px}.overview-stats span{font-size:12px;color:var(--muted)}'
        '.server-list{display:grid;gap:10px}.server-row{display:grid;grid-template-columns:minmax(0,1fr) 120px minmax(190px,auto);align-items:center;gap:16px;padding:14px;border:1px solid var(--border);border-radius:14px;background:var(--surface,rgba(127,127,127,.035))}'
        '.server-identity{display:flex;align-items:center;gap:12px;min-width:0}.server-identity>div{min-width:0}.server-identity strong,.server-identity small,.server-members strong,.server-members small{display:block}.server-identity strong{overflow-wrap:anywhere}.server-identity small,.server-members small{font-size:11px;color:var(--muted);margin-top:3px}'
        '.server-icon{width:44px;height:44px;flex:0 0 44px;border-radius:13px;object-fit:cover}.server-icon-fallback{display:grid;place-items:center;background:rgba(95,150,210,.12)}'
        '.server-members strong{font-size:19px;font-variant-numeric:tabular-nums}.server-invite{text-align:right}.invite-link{display:inline-block;padding:9px 12px;border:1px solid var(--border);border-radius:10px;text-decoration:none;font-size:12px;font-weight:700}.invite-link:hover{border-color:var(--accent)}.invite-unavailable{font-size:11px;color:var(--muted)}'
        '.overview-note{font-size:12px;margin-top:18px}'
        '@media(max-width:680px){.server-row{grid-template-columns:minmax(0,1fr) auto;gap:10px}.server-invite{grid-column:1/-1;text-align:left}.server-invite .invite-link{width:100%;box-sizing:border-box;text-align:center}.overview-stats{gap:8px}}'
        '</style></section>'
    )
    return _render("Admin · Serverübersicht", body)


@app.route("/admin/system-modules/<module_id>/edit-announcement", methods=["POST"])
def admin_edit_system_module_announcement(module_id):
    if str(session.get("user_id", "")) != "1493110334280564807":
        abort(403)
    if not _csrf_ok():
        abort(400, "CSRF-Prüfung fehlgeschlagen.")
    modules = _system_modules_read()
    module = modules.get(module_id)
    if not module or module.get("status") != "published":
        abort(404, "Veröffentlichtes Modul nicht gefunden.")
    title = request.form.get("title_" + module_id, "").strip()[:180]
    description = request.form.get("description_" + module_id, "").strip()[:3500]
    if not title or not description:
        abort(400, "Bitte Titel und Ankündigung ausfüllen.")
    try:
        _, channel_id = str(module.get("target_channel", "")).split(":", 1)
        message_id = int(module.get("published_message_id", ""))
        channel_id = int(channel_id)
    except (TypeError, ValueError):
        abort(409, "Die gespeicherte Discord-Nachricht hat keine gültigen IDs.")
    if not _bot or not _bot.loop or _bot.loop.is_closed():
        abort(503, "IronWolf ist momentan nicht mit Discord verbunden.")
    async def _edit_existing_announcement():
        channel = _bot.get_channel(channel_id)
        if channel is None:
            channel = await _bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("Der gespeicherte Ankündigungskanal ist kein Textkanal.")
        message = await channel.fetch_message(message_id)
        summary = " ".join(description.split())
        if len(summary) > 3800:
            summary = summary[:3797].rsplit(" ", 1)[0].rstrip(" .,;:") + "…"
        website_url = "https://ironwolf-bot.up.railway.app"
        embed = discord.Embed(
            title="🐺 IronWolf · New Module",
            description=f"**{title}**\n\n{summary}",
            url=website_url,
            color=discord.Color.from_rgb(74, 145, 255),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="IRONWOLF · MODULE RELEASE", icon_url=channel.guild.icon.url if channel.guild.icon else None)
        embed.add_field(name="Module", value=str(module.get("name", "IronWolf module")).replace("_", " ")[:256], inline=False)
        embed.add_field(name="Explore IronWolf", value=f"[Visit the IronWolf website]({website_url})", inline=False)
        embed.set_footer(text="Updated module announcement")
        await message.edit(embed=embed)
        return message
    try:
        future = asyncio.run_coroutine_threadsafe(_edit_existing_announcement(), _bot.loop)
        message = future.result(timeout=30)
    except Exception as exc:
        abort(502, "Discord-Nachricht konnte nicht bearbeitet werden: " + type(exc).__name__)
    module.update({
        "title": title,
        "description": description,
        "message_url": message.jump_url,
        "announcement_updated_at": datetime.now(timezone.utc).isoformat(),
    })
    modules[module_id] = module
    try:
        _system_modules_write(modules)
    except OSError:
        abort(500, "Discord-Nachricht wurde bearbeitet, aber die Dashboard-Daten konnten nicht gespeichert werden.")
    _audit_dashboard_change(message.guild.id, "System Modules", session.get("user_id"), "Edited announcement for " + str(module.get("name", "")))
    return redirect(url_for("admin_system_modules", edited="1"))


@app.route("/admin/system-modules/<module_id>/save-draft", methods=["POST"])
def admin_save_system_module_draft(module_id):
    if str(session.get("user_id", "")) != "1493110334280564807":
        abort(403)
    if not _csrf_ok():
        abort(400, "CSRF-Prüfung fehlgeschlagen.")
    modules = _system_modules_read()
    module = modules.get(module_id)
    if not module or module.get("status") == "published" or module.get("publish_blocked"):
        abort(404, "Bearbeitbarer Entwurf nicht gefunden.")
    title = request.form.get("title_" + module_id, "").strip()[:180]
    description = request.form.get("description_" + module_id, "").strip()[:3500]
    if not title or not description:
        abort(400, "Bitte Titel und Beschreibung ausfüllen.")
    module.update({"title": title, "description": description, "updated_at": datetime.now(timezone.utc).isoformat()})
    modules[module_id] = module
    _system_modules_write(modules)
    _audit_dashboard_change(int(module.get("guild_id") or 0), "System Modules", session.get("user_id"), "Saved draft " + str(module.get("name", "")))
    return redirect(url_for("admin_system_modules", saved="1"))


@app.route("/admin/system-modules/publish-selected", methods=["POST"])
def admin_publish_selected_system_modules():
    if str(session.get("user_id", "")) != "1493110334280564807":
        abort(403)
    if not _csrf_ok():
        abort(400, "CSRF-Prüfung fehlgeschlagen.")
    selected_ids = list(dict.fromkeys(request.form.getlist("selected_modules")))
    if not selected_ids:
        return redirect(url_for("admin_system_modules", select="1"))
    modules = _system_modules_read()
    channel_id = 1566181537655816303
    channel = _bot.get_channel(channel_id) if _bot else None
    if not isinstance(channel, discord.TextChannel):
        abort(503, "Der festgelegte Modul-Ankündigungskanal ist nicht verfügbar.")
    member = channel.guild.me
    perms = channel.permissions_for(member) if member else None
    if not perms or not (perms.send_messages and perms.embed_links):
        abort(403, "IronWolf benötigt „Nachrichten senden“ und „Links einbetten“ im Ankündigungskanal.")
    published_count = 0
    failures = []
    for module_id in selected_ids:
        module = modules.get(module_id)
        if not module or module.get("status") == "published" or module.get("publish_blocked"):
            failures.append(module_id)
            continue
        title = request.form.get("title_" + module_id, "").strip()[:180]
        description = request.form.get("description_" + module_id, "").strip()[:3500]
        if not title or not description:
            failures.append(module_id)
            continue
        summary = " ".join(description.split())
        if len(summary) > 3800:
            summary = summary[:3797].rsplit(" ", 1)[0].rstrip(" .,;:") + "…"
        website_url = "https://ironwolf-bot.up.railway.app"
        embed = discord.Embed(
            title="🐺 IronWolf · New Module",
            description=f"**{title}**\n\n{summary}",
            url=website_url,
            color=discord.Color.from_rgb(74, 145, 255),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="IRONWOLF · MODULE RELEASE", icon_url=channel.guild.icon.url if channel.guild.icon else None)
        embed.add_field(name="Module", value=str(module.get("name", "IronWolf module")).replace("_", " ")[:256], inline=False)
        embed.add_field(name="Explore IronWolf", value=f"[Visit the IronWolf website]({website_url})", inline=False)
        embed.set_footer(text="New feature · Module overview")
        future = asyncio.run_coroutine_threadsafe(channel.send(embed=embed), _bot.loop)
        try:
            message = future.result(timeout=25)
        except Exception:
            failures.append(module_id)
            continue
        try:
            activation_future = asyncio.run_coroutine_threadsafe(
                _bot.activate_system_module(module_id),
                _bot.loop,
            )
            activation_future.result(timeout=60)
        except Exception as exc:
            print(f"[SYSTEM MODULE] Activation failed for {module_id}: {type(exc).__name__}: {exc}", flush=True)
            try:
                asyncio.run_coroutine_threadsafe(message.delete(), _bot.loop).result(timeout=15)
            except Exception:
                pass
            failures.append(module_id)
            continue
        module.update({
            "title": title,
            "description": description,
            "target_channel": f"{channel.guild.id}:{channel.id}",
            "status": "published",
            "published_at": datetime.now(timezone.utc).isoformat(),
            "published_message_id": str(message.id),
            "activated_at": datetime.now(timezone.utc).isoformat(),
            "message_url": message.jump_url,
        })
        modules[module_id] = module
        try:
            _system_modules_write(modules)
        except OSError:
            # Do not silently count a message as published if persistence failed.
            failures.append(module_id)
            continue
        _audit_dashboard_change(channel.guild.id, "System Modules", session.get("user_id"), "Published " + str(module.get("name", "")))
        published_count += 1
    if published_count == 0 and failures:
        abort(502, "Keines der ausgewählten Module konnte vollständig veröffentlicht werden. Bitte Discord-Berechtigungen und Entwürfe prüfen.")
    return redirect(url_for("admin_system_modules", published=str(published_count)))

@app.route("/admin/system-modules/<module_id>/publish", methods=["POST"])
def admin_publish_system_module(module_id):
    if str(session.get("user_id", "")) != "1493110334280564807":
        abort(403)
    if not _csrf_ok():
        abort(400, "CSRF-Prüfung fehlgeschlagen.")
    modules = _system_modules_read()
    module = modules.get(module_id)
    if not module:
        abort(404)
    if module.get("status") == "published":
        abort(409, "Dieses Modul wurde bereits veröffentlicht.")
    if module.get("publish_blocked"):
        abort(409, "Dieses Modul ist noch in Entwicklung und kann noch nicht veröffentlicht werden.")
    title = request.form.get("title", "").strip()[:180]
    description = request.form.get("description", "").strip()[:3500]
    if not title or not description:
        abort(400, "Bitte Titel und Kurzbeschreibung angeben.")
    # All explicit module announcements go to this one channel only.
    channel_id = 1566181537655816303
    channel = _bot.get_channel(channel_id) if _bot else None
    if not isinstance(channel, discord.TextChannel):
        abort(503, "Der festgelegte Modul-Ankündigungskanal ist nicht verfügbar.")
    guild = channel.guild
    target = f"{guild.id}:{channel.id}"
    member = guild.me
    perms = channel.permissions_for(member) if member else None
    if not perms or not (perms.send_messages and perms.embed_links):
        abort(403, "IronWolf benötigt „Nachrichten senden“ und „Links einbetten“ in diesem Kanal.")
    module_name = str(module.get("name", "IronWolf module")).replace("_", " ").strip()
    # English, user-facing overview: explain the module, not its slash command.
    summary = " ".join(description.split())
    if len(summary) > 3800:
        summary = summary[:3797].rsplit(" ", 1)[0].rstrip(" .,;:") + "…"
    website_url = "https://ironwolf-bot.up.railway.app"
    embed = discord.Embed(
        title="🐺 IronWolf · New Module",
        description=f"**{title}**\n\n{summary}",
        url=website_url,
        color=discord.Color.from_rgb(74, 145, 255),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name="IRONWOLF · MODULE RELEASE", icon_url=guild.icon.url if guild.icon else None)
    embed.add_field(name="Module", value=module_name[:256], inline=False)
    embed.add_field(name="Explore IronWolf", value=f"[Visit the IronWolf website]({website_url})", inline=False)
    embed.set_footer(text="New feature · Module overview")
    future = asyncio.run_coroutine_threadsafe(channel.send(embed=embed), _bot.loop)
    try:
        message = future.result(timeout=25)
    except Exception as exc:
        abort(502, "Discord konnte die Ankündigung nicht senden: " + type(exc).__name__)
    module.update({
        "title": title,
        "description": description,
        "target_channel": target,
        "status": "published",
        "published_at": datetime.now(timezone.utc).isoformat(),
        "published_message_id": str(message.id),
        "message_url": message.jump_url,
    })
    modules[module_id] = module
    _system_modules_write(modules)
    _audit_dashboard_change(guild.id, "System Modules", session.get("user_id"), "Published " + str(module.get("name", "")))
    return redirect(url_for("admin_system_modules", published="1"))


@app.route("/admin/system-modules/<module_id>/download")
def admin_download_system_module(module_id):
    if str(session.get("user_id", "")) != "1493110334280564807":
        abort(403)
    module = _system_modules_read().get(module_id)
    if not module:
        abort(404)
    response = make_response(str(module.get("code", "")))
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    response.headers["Content-Disposition"] = 'inline; filename="' + re.sub(r"[^A-Za-z0-9_.-]", "_", str(module.get("name", "module"))) + '.py"'
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/privacy")
def public_privacy_policy():
    """Public privacy notice for Roblox OAuth review."""
    body = """
    <section class="card">
      <h1>IronWolf – Datenschutzerklärung</h1>
      <p><strong>Stand:</strong> 17. Oktober 2026</p>
      <p>IronWolf ist ein Discord-Bot mit einer Weboberfläche zur Kontoverifizierung. Diese Erklärung beschreibt die Verarbeitung bei der freiwilligen Verknüpfung eines Roblox-Kontos mit einem Discord-Konto sowie bei der Nutzung des Web-Dashboards.</p>
      <h2>Website-Besuche im Dashboard</h2>
      <p>Wenn du im Dashboard mit Discord angemeldet bist, werden dein Discord-Anzeigename, die aufgerufene Seite sowie Datum und Uhrzeit des Besuchs (UTC) für die Website-Statistik gespeichert. Diese namentlichen Besuchseinträge sind nur für den autorisierten Administrator sichtbar. Nicht angemeldete Besucher werden nicht namentlich erfasst; ihre Aufrufe fließen nur in zusammengefasste Statistiken ein. Für diese Besuchseinträge werden keine IP-Adressen oder Browser-Fingerprints gespeichert. Der Betreiber muss die anwendbare Rechtsgrundlage und eine angemessene Speicherdauer vor dem produktiven Einsatz festlegen.</p>
      <h2>Welche Daten verarbeitet werden</h2>
      <ul>
        <li>Discord-Nutzer-ID und gegebenenfalls die Discord Servers-ID, um die Verknüpfung dem richtigen Konto und Server zuzuordnen.</li>
        <li>Roblox-Benutzer-ID und Roblox-Benutzername, die Roblox nach der OAuth-Autorisierung bereitstellt.</li>
        <li>Verknüpfungs- und Verifizierungsstatus sowie Zeitstempel, die zur Vermeidung doppelter oder missbräuchlicher Verknüpfungen benötigt werden.</li>
        <li>OAuth-Statusdaten, die vorübergehend für den sicheren Abschluss des Autorisierungsablaufs benötigt werden.</li>
      </ul>
      <h2>Wofür die Daten verwendet werden</h2>
      <p>Die Daten werden ausschließlich zur Kontoverknüpfung und Verifizierung in Discord verwendet. Abhängig von der Serverkonfiguration kann IronWolf nach erfolgreicher Verifizierung eine Discord-Rolle vergeben und den Discord-Nickname auf den verifizierten Roblox-Benutzernamen setzen.</p>
      <h2>Roblox OAuth und Passwörter</h2>
      <p>Die Anmeldung und Zustimmung erfolgen auf Roblox. IronWolf fordert weder dein Roblox-Passwort noch deinen Roblox-Anmeldecode an. Die App verwendet die von Roblox im OAuth-Ablauf bereitgestellten Informationen für die oben genannten Funktionen.</p>
      <h2>Speicherung und Weitergabe</h2>
      <p>Verknüpfungsdaten werden in der vom Betreiber gehosteten Anwendungsumgebung gespeichert und sind für die Verifizierungsfunktion erforderlich. Sie werden nicht verkauft. Daten können durch die für den Betrieb notwendige Hosting-Infrastruktur verarbeitet werden. Eine Weitergabe erfolgt nur, soweit sie für die Funktion erforderlich ist, gesetzlich vorgeschrieben wird oder du sie selbst veranlasst.</p>
      <h2>Aufbewahrung und Löschung</h2>
      <p>Die Daten werden so lange gespeichert, wie die Kontoverknüpfung für die Verifizierung benötigt wird. Wenn du die Löschung oder Aufhebung einer Verknüpfung anfragen möchtest, kontaktiere den Betreiber über das <a href="https://github.com/kingsnowy14-cloud/the-isle-signin-bot/issues">GitHub-Repository von IronWolf</a>. Bitte veröffentliche dort keine privaten Kontodaten; beschreibe nur, dass du eine Datenschutzanfrage stellen möchtest, und nutze anschließend einen privaten Kontaktweg.</p>
      <h2>Deine Wahl</h2>
      <p>Die Verknüpfung ist freiwillig. Du kannst die Autorisierung auf Roblox abbrechen, bevor du zustimmst. Ohne Zustimmung kann die Roblox-Verifizierung nicht abgeschlossen werden.</p>
      <h2>Kontakt</h2>
      <p>Für Datenschutzanfragen nutze zunächst das <a href="https://github.com/kingsnowy14-cloud/the-isle-signin-bot">IronWolf-Projekt auf GitHub</a>. Diese Seite benennt derzeit keine postalische Anschrift oder direkte E-Mail-Adresse des Betreibers; diese Kontaktdaten sollten ergänzt werden, bevor die App öffentlich eingereicht wird.</p>
    </section>
    """
    return make_response(_page("Datenschutzerklärung – IronWolf", body), 200)


@app.route("/terms")
def public_terms_of_service():
    """Public terms of service for Roblox OAuth review."""
    body = """
    <section class="card">
      <h1>IronWolf – Nutzungsbedingungen</h1>
      <p><strong>Stand:</strong> 17. Oktober 2026</p>
      <h2>1. Zweck des Dienstes</h2>
      <p>IronWolf bietet Funktionen für Discord-Communitys, darunter die freiwillige Verknüpfung eines Roblox-Kontos zur Identitätsbestätigung innerhalb eines Discord Serverss.</p>
      <h2>2. Nutzung und Autorisierung</h2>
      <p>Du musst zur Nutzung berechtigt sein, die angegebenen Konten zu verwenden. Die Roblox-Verknüpfung wird über den offiziellen OAuth-Ablauf von Roblox autorisiert. Teile IronWolf niemals dein Roblox-Passwort mit.</p>
      <h2>3. Verifizierungsfunktionen</h2>
      <p>Nach erfolgreicher Autorisierung kann IronWolf Roblox-Kontoinformationen speichern und – abhängig von der Konfiguration und den Berechtigungen des Discord-Bots – eine Discord-Rolle vergeben oder den Discord-Nickname ändern. Das Ergebnis kann von den Einstellungen und Berechtigungen des jeweiligen Discord Serverss abhängen.</p>
      <h2>4. Missbrauch</h2>
      <p>Du darfst den Dienst nicht zur Täuschung, zum Umgehen von Sicherheitsmaßnahmen, zur unbefugten Kontonutzung oder für rechtswidrige Zwecke verwenden. Versuche nicht, den OAuth-Ablauf zu manipulieren oder fremde Konten zu verknüpfen.</p>
      <h2>5. Verfügbarkeit und Änderungen</h2>
      <p>Der Dienst wird ohne Garantie einer ununterbrochenen Verfügbarkeit bereitgestellt. Funktionen können aus Sicherheits-, Wartungs- oder technischen Gründen geändert oder eingestellt werden.</p>
      <h2>6. Externe Dienste</h2>
      <p>Roblox und Discord sind eigenständige Dienste und unterliegen ihren jeweiligen Nutzungsbedingungen und Datenschutzbestimmungen. IronWolf wird nicht von Roblox oder Discord betrieben oder offiziell unterstützt, sofern nicht ausdrücklich anders angegeben.</p>
      <h2>7. Datenschutz und Anfragen</h2>
      <p>Informationen zur Verarbeitung von Kontodaten findest du in der <a href="/privacy">Datenschutzerklärung</a>. Für Support- oder Datenschutzanfragen besuche das <a href="https://github.com/kingsnowy14-cloud/the-isle-signin-bot">IronWolf-Projekt auf GitHub</a>. Veröffentliche keine Passwörter, Tokens oder anderen vertraulichen Daten.</p>
    </section>
    """
    return make_response(_page("Nutzungsbedingungen – IronWolf", body), 200)


@app.errorhandler(401)
def dashboard_auth_expired(error):
    """Keep expired Discord sessions actionable instead of showing a broken page."""
    session.clear()
    body = (
        '<section class="card"><h1>Discord Session Expired</h1>'
        '<p>Your session is no longer valid. Melde dich erneut über Discord an, '
        'um zum Dashboard zurückzukehren.</p>'
        '<a class="button" href="/login">Sign in with Discord again</a></section>'
    )
    return make_response(_page("Erneut anmelden", body), 401)

def _website_error_response(status, title, message, action_label="Back to IronWolf", action_url="/"):
    """Render a friendly public error page without exposing infrastructure details."""
    body = (
        '<section class="card" style="max-width:760px;margin:8vh auto;text-align:center">'
        '<div style="font-size:52px;line-height:1.2;margin-bottom:16px" aria-hidden="true">🐺</div>'
        '<p style="letter-spacing:2px;text-transform:uppercase;font-weight:800;color:var(--accent)">IRONWOLF · WEBSITE</p>'
        '<h1>' + html.escape(title) + '</h1>'
        '<p>' + html.escape(message) + '</p>'
        '<a class="button" href="' + html.escape(action_url, quote=True) + '">' + html.escape(action_label) + '</a>'
        '<p style="font-size:12px;margin-top:24px">Please try again in a moment.</p>'
        '</section>'
    )
    response = make_response(_page(title, body), status)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.errorhandler(404)
def website_page_not_found(error):
    return _website_error_response(
        404,
        "Page not found",
        "This page does not exist or may have moved. You can return to the IronWolf homepage.",
    )


@app.errorhandler(500)
def website_internal_error(error):
    return _website_error_response(
        500,
        "Something went wrong",
        "IronWolf is having a temporary technical problem. Please try again shortly.",
        "Try again",
        request.path or "/",
    )


@app.errorhandler(503)
def website_unavailable(error):
    return _website_error_response(
        503,
        "Temporarily unavailable",
        "IronWolf is temporarily unavailable, for example because of maintenance. Please try again shortly.",
        "Try again",
        request.path or "/",
    )


def _require_login():
    if not session.get("access_token"):
        return redirect(url_for("login", next=request.full_path))
    return None


def _refresh_discord_access_token(force=False):
    """Refresh Discord OAuth credentials silently so dashboard users stay signed in."""
    if not session.get("refresh_token"):
        return bool(session.get("access_token"))

    expires_at = float(session.get("access_token_expires_at", 0) or 0)
    if not force and expires_at > time.time() + 90 and session.get("access_token"):
        return True

    try:
        response = requests.post(
            DISCORD_API + "/oauth2/token",
            data={
                "client_id": _env("DISCORD_CLIENT_ID"),
                "client_secret": _env("DISCORD_CLIENT_SECRET"),
                "grant_type": "refresh_token",
                "refresh_token": session["refresh_token"],
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        session["access_token"] = payload["access_token"]
        # Discord may rotate refresh tokens. Always keep the newest one.
        if payload.get("refresh_token"):
            session["refresh_token"] = payload["refresh_token"]
        session["access_token_expires_at"] = time.time() + int(payload.get("expires_in", 604800))
        session.permanent = True
        return True
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        print(f"[DASHBOARD AUTH] Discord token refresh failed: {type(exc).__name__}", flush=True)
        session.clear()
        return False


def _api_get(path):
    if not _refresh_discord_access_token():
        return None
    response = requests.get(
        DISCORD_API + path,
        headers={"Authorization": "Bearer " + session["access_token"]},
        timeout=10,
    )
    if response.status_code == 401:
        if not _refresh_discord_access_token(force=True):
            return None
        response = requests.get(
            DISCORD_API + path,
            headers={"Authorization": "Bearer " + session["access_token"]},
            timeout=10,
        )
    if response.status_code == 401:
        session.clear()
        return None
    response.raise_for_status()
    return response.json()


def _user_guilds():
    # Cache Discord's guild list briefly to avoid rate-limiting on redirects and page navigation.
    user_key = str(session.get("user_id") or "")
    now = time.monotonic()
    with _guild_cache_lock:
        cached = _guild_cache.get(user_key)
        if cached and now - cached["time"] <= _GUILD_CACHE_TTL:
            return cached["guilds"]

    try:
        guilds = _api_get("/users/@me/guilds?with_counts=true")
    except requests.HTTPError as exc:
        response = exc.response
        if response is not None and response.status_code == 429:
            with _guild_cache_lock:
                cached = _guild_cache.get(user_key)
            if cached and now - cached["time"] <= _GUILD_CACHE_STALE_TTL:
                print("[DASHBOARD] Discord rate limit; using briefly cached guild list.", flush=True)
                return cached["guilds"]
            print("[DASHBOARD] Discord rate limit while loading guild list; no usable cache.", flush=True)
            abort(503, "Discord begrenzt gerade Anfragen. Bitte warte kurz und lade die Seite erneut.")
        raise
    except requests.RequestException as exc:
        print(f"[DASHBOARD] Discord API request failed while loading guild list: {type(exc).__name__}", flush=True)
        abort(502, "Discord ist momentan nicht erreichbar. Bitte versuche es später erneut.")

    if guilds is None:
        # _api_get clears an expired OAuth session on HTTP 401. Return a
        # deliberate login response instead of treating it as a bad API payload.
        abort(401, "Your Discord session has expired. Please sign in again.")
    if not isinstance(guilds, list):
        abort(502, "Discord hat eine unerwartete Antwort auf die Serverliste geliefert.")
    with _guild_cache_lock:
        _guild_cache[user_key] = {"guilds": guilds, "time": now}
    return guilds


def _authorized_guild(guild_id):
    login = _require_login()
    if login:
        return None, login
    try:
        target = int(guild_id)
    except (TypeError, ValueError):
        abort(404)
    matches = [
        item for item in _user_guilds()
        if str(item.get("id")) == str(target)
        and (int(item.get("permissions", "0")) & (MANAGE_GUILD | ADMINISTRATOR))
    ]
    guild = _bot.get_guild(target) if _bot else None
    if not matches or guild is None:
        print(
            f"[DASHBOARD] Guild authorization failed: guild={target}, "
            f"oauth_match={bool(matches)}, bot_in_guild={guild is not None}.",
            flush=True,
        )
        abort(403, "Server unavailable: Check that the bot is still in the server and that your Discord account has Manage Server permission.")
    return guild, None


def _module_records(guild_id):
    cfg = _config.get(str(guild_id), {})
    disabled = set(cfg.get("disabled_modules", []))
    modules = {}
    for command in _bot.commands:
        if command.hidden or command.name == "help":
            continue
        cog = command.cog
        if cog is not None:
            modules[cog.__class__.__name__] = cog.__class__.__name__
    for command in _bot.tree.walk_commands():
        if isinstance(command, app_commands.Group):
            continue
        cog = getattr(command, "binding", None)
        if cog is not None:
            modules[cog.__class__.__name__] = cog.__class__.__name__
    return [
        {"name": name, "enabled": name not in disabled}
        for name in sorted(modules, key=str.lower)
    ]


def _command_records(guild_id):
    cfg = _config.get(str(guild_id), {})
    disabled = set(cfg.get("disabled_commands", []))
    disabled_modules = set(cfg.get("disabled_modules", []))
    records = []
    seen = set()
    hidden_server_builders = {"theislebau", "serverbau", "serverRPbau".casefold(), "developerbuild", "filmserver"}
    for command in _bot.walk_commands():
        if command.hidden or command.name == "help" or command.name.casefold() in hidden_server_builders:
            continue
        qualified_name = command.qualified_name
        key = f"prefix:!{qualified_name}"
        if key in seen:
            continue
        seen.add(key)
        cog = command.cog
        module_name = cog.__class__.__name__ if cog is not None else None
        enabled = key not in disabled and f"prefix:.{qualified_name}" not in disabled and module_name not in disabled_modules
        records.append({"key": key, "name": "! / ." + qualified_name, "kind": "Prefix", "enabled": enabled, "cog": command.cog_name or "Allgemein"})
    for command in _bot.tree.walk_commands():
        if isinstance(command, app_commands.Group):
            continue
        key = f"slash:/{command.qualified_name}"
        if key in seen:
            continue
        seen.add(key)
        cog = getattr(command, "binding", None)
        module_name = cog.__class__.__name__ if cog is not None else None
        records.append({"key": key, "name": "/" + command.qualified_name, "kind": "Slash", "enabled": key not in disabled and module_name not in disabled_modules, "cog": module_name or "Allgemein"})
    return sorted(records, key=lambda item: (item["cog"].lower(), item["name"].lower()))


def _audit_dashboard_change(guild_id, action, actor_id, details):
    """Store a bounded, server-local audit trail of dashboard configuration changes."""
    cfg = _guild_config(guild_id)
    records = cfg.setdefault("dashboard_audit_log", [])
    records.append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "actor_id": str(actor_id or "unknown"),
        "action": str(action)[:100],
        "details": str(details)[:500],
    })
    del records[:-200]
    _save_json(data_path("config.json"), _config)


def _guild_channels(guild):
    return [(channel.id, channel.name) for channel in guild.text_channels]


def _guild_roles(guild):
    return [(role.id, role.name) for role in guild.roles if not role.is_default() and not role.managed]


def _whitelist_picker(field_name, items, selected, label, picker_id):
    selected = {str(value) for value in (selected or [])}
    rows = []
    for item_id, item_label in items:
        value = str(item_id)
        checked = " checked" if value in selected else ""
        safe_label = html.escape(str(item_label))
        rows.append(
            '<label class="wl-option" data-search="' + html.escape(str(item_label).lower(), quote=True) + '">'
            '<input type="checkbox" name="' + html.escape(field_name, quote=True) + '" value="' + value + '"' + checked + '>'
            '<span>' + safe_label + '</span></label>'
        )
    count = len(selected)
    return (
        '<div class="wl-picker" id="' + html.escape(picker_id, quote=True) + '">'
        '<input class="wl-search" type="search" placeholder="🔎 Rolle oder Kanal suchen…" aria-label="' + html.escape(label, quote=True) + ' durchsuchen">'
        '<details><summary><strong>' + html.escape(label) + '</strong><span class="wl-count">' + str(count) + ' ausgewählt</span></summary>'
        '<div class="wl-options">' + (''.join(rows) if rows else '<small>Keine Einträge vorhanden.</small>') + '</div>'
        '</details></div>'
        '<style>.wl-picker{margin:8px 0 12px}.wl-picker details{border:1px solid var(--border);border-radius:10px;padding:9px 11px;background:rgba(127,127,127,.035)}'
        '.wl-picker summary{display:flex;justify-content:space-between;align-items:center;gap:10px;cursor:pointer;list-style:none}.wl-picker summary::-webkit-details-marker{display:none}'
        '.wl-count{font-size:12px;color:var(--muted);white-space:nowrap}.wl-search{width:100%;box-sizing:border-box;margin:0 0 8px;padding:9px;border:1px solid var(--border);border-radius:8px;background:var(--card);color:inherit}'
        '.wl-options{max-height:180px;overflow:auto;display:grid;gap:3px}.wl-option{display:flex!important;align-items:center;gap:9px;padding:7px 8px;border-radius:7px;cursor:pointer;font-weight:400!important;margin:0!important}'
        '.wl-option:hover{background:rgba(127,127,127,.10)}.wl-option input{width:auto!important;margin:0}</style>'
        '<script>(function(){if(window.__iwWhitelistPicker)return;window.__iwWhitelistPicker=true;'
        'document.addEventListener("input",function(e){if(!e.target.matches(".wl-search"))return;var box=e.target.closest(".wl-picker");var q=e.target.value.toLowerCase();if(q)box.querySelector("details").open=true;box.querySelectorAll(".wl-option").forEach(function(row){row.hidden=!row.dataset.search.includes(q);});});'
        'document.addEventListener("change",function(e){if(!e.target.matches(".wl-option input"))return;var box=e.target.closest(".wl-picker");var n=box.querySelectorAll(".wl-option input:checked").length;box.querySelector(".wl-count").textContent=n+" ausgewählt";});})();</script>'
    )


_PAGE_VIEWS_SCHEMA_READY = False
_PAGE_VIEWS_SCHEMA_LOCK = threading.Lock()


def _ensure_page_views_schema(conn):
    global _PAGE_VIEWS_SCHEMA_READY
    if _PAGE_VIEWS_SCHEMA_READY:
        return
    with _PAGE_VIEWS_SCHEMA_LOCK:
        if _PAGE_VIEWS_SCHEMA_READY:
            return
        conn.execute("CREATE TABLE IF NOT EXISTS page_views (day TEXT NOT NULL, path TEXT NOT NULL, views INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,path))")
        conn.execute("""CREATE TABLE IF NOT EXISTS website_visitor_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            visited_at TEXT NOT NULL,
            discord_name TEXT NOT NULL,
            path TEXT NOT NULL
        )""")
        _PAGE_VIEWS_SCHEMA_READY = True


@app.before_request
def log_dashboard_navigation():
    """Log module-page requests and count anonymous aggregate website views."""
    if request.method == "GET":
        path = request.path or "/"
        ignored = ("/static/", "/api/", "/uploads/", "/admin/")
        assets = (".js", ".css", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico", ".woff", ".woff2", ".map")
        if not path.startswith(ignored) and path not in {"/favicon.ico", "/robots.txt"} and not path.lower().endswith(assets):
            try:
                with sqlite3.connect(str(data_path("website_page_views.sqlite3")), timeout=0.25) as conn:
                    # Analytics are best-effort and must never hold up dashboard navigation.
                    conn.execute("PRAGMA busy_timeout=250")
                    _ensure_page_views_schema(conn)
                    conn.execute("INSERT INTO page_views(day,path,views) VALUES(date('now'),?,1) ON CONFLICT(day,path) DO UPDATE SET views=views+1", (path[:300],))
                    discord_name = str(session.get("discord_username", "")).strip()
                    if discord_name:
                        conn.execute(
                            "INSERT INTO website_visitor_events(visited_at,discord_name,path) VALUES(?,?,?)",
                            (datetime.now(timezone.utc).isoformat(timespec="seconds"), discord_name[:100], path[:300]),
                        )
            except sqlite3.Error as exc:
                print(f"[WEBSITE STATS] Could not record page view: {type(exc).__name__}", flush=True)
    if request.path.startswith("/guild/"):
        print(
            f"[DASHBOARD NAV] {request.method} {request.path} "
            f"query={request.query_string.decode('utf-8', errors='replace')[:200]} "
            f"referer={request.referrer or '-'}",
            flush=True,
        )


@app.after_request
def security_headers(response):
    if request.path.startswith("/guild/"):
        print(
            f"[DASHBOARD NAV] response={response.status_code} "
            f"path={request.path} location={response.headers.get('Location', '-')}",
            flush=True,
        )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' https://cdn.discordapp.com https://media.discordapp.net data:; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
    return response


def _largest_server_category_html(guilds, ready):
    """Render a dedicated homepage department for the largest admin-managed server."""
    candidates = []
    if ready:
        for guild in guilds:
            bot_member = getattr(guild, "me", None)
            if bot_member is None and _bot and getattr(_bot, "user", None):
                bot_member = guild.get_member(_bot.user.id)
            permissions = getattr(bot_member, "guild_permissions", None)
            if not getattr(permissions, "administrator", False):
                continue
            if not getattr(guild, "chunked", False):
                continue
            humans = sum(1 for member in guild.members if not getattr(member, "bot", False))
            candidates.append((humans, str(getattr(guild, "name", "Discord-Server"))))
    largest_count, largest_name = max(candidates, default=(0, "No server available yet"))

    trend_arrow = "→"
    trend_label = "Waiting for comparison data"
    trend_class = "neutral"
    try:
        with sqlite3.connect(str(data_path("website_page_views.sqlite3")), timeout=1.0) as conn:
            conn.execute("PRAGMA busy_timeout=1000")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS website_largest_admin_server_history "
                "(recorded_at TEXT NOT NULL, human_count INTEGER NOT NULL)"
            )
            latest = conn.execute(
                "SELECT recorded_at FROM website_largest_admin_server_history ORDER BY recorded_at DESC LIMIT 1"
            ).fetchone()
            now_utc = datetime.now(timezone.utc)
            should_record = not latest
            if latest:
                try:
                    last_at = datetime.fromisoformat(latest[0])
                    if last_at.tzinfo is None:
                        last_at = last_at.replace(tzinfo=timezone.utc)
                    should_record = (now_utc - last_at).total_seconds() >= 300
                except (TypeError, ValueError):
                    should_record = True
            if should_record and ready:
                conn.execute(
                    "INSERT INTO website_largest_admin_server_history(recorded_at,human_count) VALUES(?,?)",
                    (now_utc.isoformat(timespec="seconds"), largest_count),
                )
            history = conn.execute(
                "SELECT human_count FROM website_largest_admin_server_history ORDER BY recorded_at DESC LIMIT 2"
            ).fetchall()
        if len(history) >= 2:
            previous = int(history[1][0] or 0)
            if largest_count > previous:
                trend_arrow, trend_label, trend_class = "↗", "Member count is rising", "up"
            elif largest_count < previous:
                trend_arrow, trend_label, trend_class = "↘", "Member count is falling", "down"
            else:
                trend_arrow, trend_label, trend_class = "→", "Member count is stable", "neutral"
    except sqlite3.Error as exc:
        print(f"[WEBSITE STATS] Largest admin server history unavailable: {type(exc).__name__}", flush=True)

    safe_name = html.escape(largest_name)
    return (
        '<section id="iw-largest-server-department" aria-labelledby="iw-largest-server-heading">'
        '<div class="iw-dept-top"><span class="iw-dept-eyebrow">IRONWOLF // SERVER INTELLIGENCE</span>'
        '<span class="iw-dept-live"><i></i> LIVE STATISTICS</span></div>'
        '<div class="iw-dept-main"><div class="iw-dept-copy">'
        '<span class="iw-dept-index">01 / SERVER RANKING</span>'
        '<h2 id="iw-largest-server-heading">Largest Server with Admin Permissions</h2>'
        '<p>The largest Discord server where IronWolf has Administrator permissions. Only human members are counted — bots are excluded.</p>'
        '<div class="iw-dept-server-name">' + safe_name + '</div>'
        '<div class="iw-dept-trend ' + trend_class + '"><span class="iw-trend-arrow" aria-hidden="true">' + trend_arrow + '</span> ' + trend_label + '</div>'
        '</div><div class="iw-dept-count-wrap"><span class="iw-dept-count-label"><svg class="iw-dept-chart" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 19V5M4 19h17"/><path d="m7 15 4-4 3 2 6-7"/></svg>HUMAN MEMBERS</span>'
        '<strong class="iw-dept-count" data-count="' + str(largest_count) + '">' + f'{largest_count:,}' + '</strong>'
        '<span class="iw-dept-count-foot">Current member count</span></div></div>'
        '<div class="iw-dept-bottom"><span>Automatically refreshed when the page loads</span>'
        '<span>Trend history measured every 5 minutes</span></div></section>'
    )



def _top_ironwolf_servers_html(guilds, ready):
    """Show the three largest connected IronWolf servers by exact human-member count."""
    if not ready:
        return ""
    candidates = []
    for guild in guilds:
        if not getattr(guild, "chunked", False):
            continue
        humans = sum(1 for member in guild.members if not getattr(member, "bot", False))
        candidates.append((humans, guild))
    candidates.sort(key=lambda item: (-item[0], str(item[1].name).casefold()))
    top = candidates[:3]
    if not top:
        return ""
    try:
        promoted = _server_promotion_read()
    except Exception:
        promoted = {}
    cards = []
    for rank, (humans, guild) in enumerate(top, start=1):
        icon_asset = getattr(guild, "icon", None)
        avatar = (
            '<img class="iw-top-avatar" src="' + html.escape(icon_asset.url, quote=True) + '" alt="" loading="lazy">'
            if icon_asset else
            '<span class="iw-top-avatar iw-top-avatar-fallback">' + html.escape(str(guild.name or "S")[:1].upper()) + '</span>'
        )
        is_promoted = isinstance(promoted.get(str(guild.id)), dict)
        promote_button = (
            '<a class="iw-top-promote" href="/server-promotion#promotion-server-' + html.escape(str(guild.id), quote=True) + '">View server promotion ↗</a>'
            if is_promoted else ""
        )
        cards.append(
            '<article class="iw-top-card"><span class="iw-top-rank">#' + str(rank) + '</span>'
            '<div class="iw-top-server">' + avatar + '<div class="iw-top-name"><h3>' +
            html.escape(str(guild.name)) + '</h3><span>' +
            ("FEATURED IN PROMOTE" if is_promoted else "IRONWOLF CONNECTED") +
            '</span></div></div><div class="iw-top-count"><strong>' + f"{humans:,}" +
            '</strong><small>HUMAN MEMBERS</small></div>' + promote_button + '</article>'
        )
    return (
        '<style>'
        '#iw-top-servers{position:relative;overflow:hidden;margin:26px 0;padding:clamp(22px,3.4vw,36px);border-radius:22px;border:1px solid rgba(151,115,255,.4);background:radial-gradient(ellipse at 90% 0%,rgba(151,80,255,.22),transparent 38%),radial-gradient(ellipse at 0% 100%,rgba(41,111,255,.16),transparent 44%),linear-gradient(135deg,#17132e,#10172d 58%,#111d36);box-shadow:0 20px 60px rgba(0,0,0,.32)}'
        '#iw-top-servers .iw-top-heading{display:flex;justify-content:space-between;align-items:center;gap:18px;flex-wrap:wrap}'
        '#iw-top-servers .iw-top-heading span{font-size:10px;font-weight:950;letter-spacing:1.8px;color:#c2aaff}'
        '#iw-top-servers h2{margin:8px 0;color:#f5f2ff;font-size:clamp(23px,3vw,32px);font-weight:950}'
        '#iw-top-servers .iw-top-heading p{max-width:680px;margin:0;color:#b1b8d5;font-size:13px;line-height:1.6}'
        '#iw-top-servers .iw-top-live{color:#70efc0!important}'
        '#iw-top-servers .iw-top-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-top:22px}'
        '#iw-top-servers .iw-top-card{position:relative;display:flex;flex-direction:column;min-width:0;padding:18px;border:1px solid rgba(161,137,255,.25);border-radius:16px;background:linear-gradient(155deg,rgba(37,34,72,.88),rgba(14,24,48,.94));transition:transform .2s,border-color .2s}'
        '#iw-top-servers .iw-top-card:hover{transform:translateY(-3px);border-color:rgba(166,135,255,.7)}'
        '#iw-top-servers .iw-top-rank{position:absolute;top:13px;right:14px;padding:5px 9px;border-radius:8px;background:rgba(155,119,255,.16);color:#d2c0ff;font-size:12px;font-weight:950}'
        '#iw-top-servers .iw-top-server{display:flex;align-items:center;gap:12px;padding-right:42px;min-width:0}'
        '#iw-top-servers .iw-top-avatar{width:48px;height:48px;flex:0 0 48px;object-fit:cover;border-radius:14px;border:1px solid rgba(180,160,255,.32)}'
        '#iw-top-servers .iw-top-avatar-fallback{display:grid;place-items:center;background:rgba(145,112,255,.2);color:#e1d6ff;font-size:20px;font-weight:900}'
        '#iw-top-servers .iw-top-name{min-width:0}#iw-top-servers .iw-top-name h3{margin:0;color:#f6f3ff;font-size:15px;overflow-wrap:anywhere}'
        '#iw-top-servers .iw-top-name span{display:block;margin-top:5px;color:#9eabcc;font-size:9px;font-weight:850;letter-spacing:1px}'
        '#iw-top-servers .iw-top-count{display:grid;gap:3px;margin:20px 0 14px;padding-top:14px;border-top:1px solid rgba(173,158,255,.14)}'
        '#iw-top-servers .iw-top-count strong{color:#fff;font-size:clamp(30px,4vw,40px);font-weight:1000;line-height:1;font-variant-numeric:tabular-nums}'
        '#iw-top-servers .iw-top-count small{color:#aab7d7;font-size:9px;font-weight:900;letter-spacing:1.5px}'
        '#iw-top-servers .iw-top-promote{display:flex;justify-content:center;margin-top:auto;padding:10px 12px;border:1px solid rgba(164,132,255,.35);border-radius:10px;background:linear-gradient(110deg,rgba(126,83,225,.28),rgba(46,111,194,.22));color:#e4dcff;font-size:11px;font-weight:850;text-decoration:none}'
        '#iw-top-servers .iw-top-foot{margin:16px 0 0;color:#8594b8;font-size:10px}'
        '@media(max-width:720px){#iw-top-servers .iw-top-grid{grid-template-columns:1fr}}'
        '</style>'
        '<section id="iw-top-servers" aria-labelledby="iw-top-servers-heading">'
        '<div class="iw-top-heading"><div><span>IRONWOLF NETWORK // COMMUNITY RANKING</span>'
        '<h2 id="iw-top-servers-heading">Top 3 IronWolf Servers</h2>'
        '<p>The three largest Discord communities connected to IronWolf, ranked by human members. Bots are excluded.</p>'
        '</div><span class="iw-top-live">● LIVE RANKING</span></div>'
        '<div class="iw-top-grid">' + "".join(cards) + '</div>'
        '<p class="iw-top-foot">Ranking uses complete Discord member data. Only human accounts are counted.</p></section>'
    )


def _public_status_panel():
    """Render live system status and a visually separate largest-server department."""
    ready = bool(_bot and getattr(_bot, "is_ready", lambda: False)())
    guilds = list(getattr(_bot, "guilds", []) or []) if _bot else []
    guild_count = len(guilds) if ready else 0
    member_count = sum(int(getattr(guild, "member_count", 0) or 0) for guild in guilds) if ready else 0
    prefix_count = sum(1 for command in getattr(_bot, "commands", []) if not getattr(command, "hidden", False)) if ready else 0
    slash_count = sum(1 for command in _bot.tree.walk_commands() if not isinstance(command, app_commands.Group)) if ready else 0
    command_count = prefix_count + slash_count

    status_label = "ONLINE" if ready else "OFFLINE"
    status_class = "is-online" if ready else "is-offline"
    invite_url = "https://discord.com/oauth2/authorize?client_id=1558547445187743804&scope=bot%20applications.commands&permissions=0"
    largest_department = _largest_server_category_html(guilds, ready)
    top_servers_department = _top_ironwolf_servers_html(guilds, ready)
    return (
        '<style>'
        '#ironwolf-status{padding:clamp(22px,3vw,38px);border:1px solid rgba(89,190,255,.3);'
        'background:radial-gradient(ellipse at 12% 0%,rgba(0,195,255,.13),transparent 42%),'
        'radial-gradient(ellipse at 100% 100%,rgba(109,86,255,.13),transparent 42%),'
        'linear-gradient(145deg,rgba(10,25,43,.98),rgba(8,14,29,.98));'
        'box-shadow:0 0 0 1px rgba(57,171,255,.06),0 24px 80px rgba(0,0,0,.42),inset 0 1px rgba(255,255,255,.05)}'
        '#ironwolf-status .iw-kicker{display:inline-flex;align-items:center;gap:9px;padding:7px 12px;border:1px solid rgba(73,199,255,.32);'
        'border-radius:999px;background:rgba(20,139,205,.12);color:#9ee8ff;font-size:11px;font-weight:950;letter-spacing:1.6px}'
        '#ironwolf-status .iw-live{display:inline-flex;align-items:center;gap:10px;font-size:clamp(23px,3vw,30px);font-weight:1000;margin:18px 0 4px}'
        '#ironwolf-status .iw-dot{width:11px;height:11px;border-radius:50%;background:#ff718b;box-shadow:0 0 15px currentColor}'
        '#ironwolf-status .is-online .iw-dot{background:#45f0b0;color:#45f0b0;animation:iw-pulse 1.8s infinite}'
        '#ironwolf-status .is-offline .iw-dot{background:#ff718b;color:#ff718b}'
        '#ironwolf-status .is-online .iw-live{color:#62f2c0}#ironwolf-status .is-offline .iw-live{color:#ff879b}'
        '#ironwolf-status .iw-subtitle{margin:0;color:#9eb4ca;font-size:13px}'
        '#ironwolf-status .iw-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin:28px 0 26px}'
        '#ironwolf-status .iw-metric{position:relative;overflow:hidden;min-height:126px;padding:20px;border-radius:16px;border:1px solid rgba(92,185,235,.25);'
        'background:linear-gradient(145deg,rgba(21,48,70,.76),rgba(12,25,43,.82));box-shadow:inset 0 1px rgba(255,255,255,.04)}'
        '#ironwolf-status .iw-metric-label{display:block;color:#a8bed2;font-size:12px;font-weight:750;letter-spacing:.35px}'
        '#ironwolf-status .iw-number{display:block;margin:8px 0 2px;color:#f1faff;font-size:clamp(29px,3.3vw,38px);font-weight:1000;line-height:1.1;font-variant-numeric:tabular-nums}'
        '#ironwolf-status .iw-detail{display:block;color:#87a5bd;font-size:11px;margin-top:8px}'
        '#iw-largest-server-department{position:relative;overflow:hidden;margin:26px 0;padding:clamp(22px,3.4vw,36px);border-radius:22px;'
        'border:1px solid rgba(64,209,255,.42);background:radial-gradient(ellipse at 85% 15%,rgba(105,83,255,.22),transparent 35%),'
        'radial-gradient(ellipse at 0% 100%,rgba(0,203,255,.17),transparent 45%),linear-gradient(135deg,#0b2035 0%,#10152c 55%,#111b36 100%);'
        'box-shadow:0 20px 60px rgba(0,0,0,.34),inset 0 1px rgba(255,255,255,.09)}'
        '#iw-largest-server-department:before{content:"";position:absolute;left:0;top:0;width:100%;height:3px;background:linear-gradient(90deg,#35dcff,#8e79ff,#35dcff)}'
        '#iw-largest-server-department .iw-dept-top{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;align-items:center}'
        '#iw-largest-server-department .iw-dept-eyebrow{font-size:11px;letter-spacing:2px;font-weight:950;color:#91e8ff}'
        '#iw-largest-server-department .iw-dept-live{font-size:10px;letter-spacing:1px;color:#6df0c0;font-weight:900}'
        '#iw-largest-server-department .iw-dept-live i{display:inline-block;width:7px;height:7px;border-radius:50%;background:#55efb9;margin-right:7px;box-shadow:0 0 12px #55efb9}'
        '#iw-largest-server-department .iw-dept-main{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:24px;align-items:center;margin:26px 0}'
        '#iw-largest-server-department .iw-dept-index{font-size:10px;color:#849db8;letter-spacing:1.5px;font-weight:850}'
        '#iw-largest-server-department h2{margin:9px 0;color:#f4fbff;font-size:clamp(22px,3vw,31px);font-weight:950;letter-spacing:-.7px}'
        '#iw-largest-server-department p{max-width:620px;margin:0;color:#a9bfd3;font-size:13px;line-height:1.65}'
        '#iw-largest-server-department .iw-dept-server-name{margin-top:16px;color:#8ee9ff;font-weight:850;font-size:14px}'
        '#iw-largest-server-department .iw-dept-trend{margin-top:12px;font-size:12px;font-weight:900}'
        '#iw-largest-server-department .iw-dept-trend.up{color:#62efb7}#iw-largest-server-department .iw-dept-trend.down{color:#ff879b}#iw-largest-server-department .iw-dept-trend.neutral{color:#a7bad0}'
        '#iw-largest-server-department .iw-trend-arrow{display:inline-block;font-size:23px;vertical-align:-2px;margin-right:5px}'
        '#iw-largest-server-department .iw-dept-trend.up .iw-trend-arrow{animation:iw-arrow-rise 1.15s cubic-bezier(.2,.8,.2,1) both}'
        '#iw-largest-server-department .iw-dept-count-wrap{opacity:.82;transform:translateY(14px);transition:opacity .7s ease,transform .7s ease}'
        '#iw-largest-server-department.is-visible .iw-dept-count-wrap{opacity:1;transform:translateY(0)}'
        '#iw-largest-server-department .iw-dept-chart{display:inline-block;width:15px;height:15px;margin-right:7px;vertical-align:-3px;color:#75e5ff}'
        '@keyframes iw-arrow-rise{0%{opacity:0;transform:translateY(12px) scale(.8)}65%{opacity:1;transform:translateY(-5px) scale(1.12)}100%{opacity:1;transform:translateY(0) scale(1)}}'
        '#iw-largest-server-department .iw-dept-count-wrap{min-width:220px;padding:23px;border:1px solid rgba(103,211,255,.25);border-radius:18px;text-align:center;'
        'background:rgba(3,13,30,.42);box-shadow:inset 0 1px rgba(255,255,255,.06)}'
        '#iw-largest-server-department .iw-dept-count-label{display:block;color:#91cce4;font-size:10px;letter-spacing:1.8px;font-weight:950}'
        '#iw-largest-server-department .iw-dept-count{display:block;margin:10px 0;color:#fff;font-size:clamp(40px,6vw,58px);line-height:1;font-weight:1000;letter-spacing:-2px;text-shadow:0 0 28px rgba(53,214,255,.25);font-variant-numeric:tabular-nums}'
        '#iw-largest-server-department .iw-dept-count-foot{font-size:11px;color:#8ea8c0}'
        '#iw-largest-server-department .iw-dept-bottom{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;padding-top:15px;border-top:1px solid rgba(117,192,226,.16);color:#819bb5;font-size:10px}'
        '#ironwolf-status .iw-actions{display:flex;gap:10px;flex-wrap:wrap}#ironwolf-status .iw-actions .button{margin-top:0}'
        '#ironwolf-status .iw-actions .button:first-child{background:linear-gradient(110deg,#16c8f4,#438cff);color:#031421;border:1px solid rgba(131,231,255,.65)}'
        '#ironwolf-status .iw-note{font-size:11px;margin:17px 0 0;color:#819ab1}'
        '@keyframes iw-pulse{0%,100%{box-shadow:0 0 0 0 rgba(69,240,176,.45),0 0 14px #45f0b0}50%{box-shadow:0 0 0 7px rgba(69,240,176,0),0 0 20px #45f0b0}}'
        '@media(max-width:720px){#ironwolf-status .iw-metrics{grid-template-columns:1fr;gap:10px}#iw-largest-server-department .iw-dept-main{grid-template-columns:1fr}#iw-largest-server-department .iw-dept-count-wrap{min-width:0}}'
        '@media(prefers-reduced-motion:reduce){#ironwolf-status *,#iw-largest-server-department *{animation:none!important;transition:none!important}}'
        '</style>'
        '<section class="card" id="ironwolf-status">'
        '<span class="iw-kicker">IRONWOLF // LIVE SYSTEM STATUS</span>'
        '<div class="' + status_class + '"><h2 class="iw-live"><span class="iw-dot"></span>' + status_label + '</h2></div>'
        '<p class="iw-subtitle">Live system telemetry · Status direkt aus dem laufenden Bot-Prozess</p>'
        '<div class="iw-metrics">'
        '<div class="iw-metric"><span class="iw-metric-label">DISCORD SERVERS</span><strong class="iw-number" data-count="' + str(guild_count) + '">' + f'{guild_count:,}' + '</strong><span class="iw-detail">Aktive Serververbindungen</span></div>'
        '<div class="iw-metric"><span class="iw-metric-label">TRACKED MEMBERS</span><strong class="iw-number" data-count="' + str(member_count) + '">' + f'{member_count:,}' + '</strong><span class="iw-detail">Mitglieder über alle Server</span></div>'
        '<div class="iw-metric"><span class="iw-metric-label">AVAILABLE COMMANDS</span><strong class="iw-number" data-count="' + str(command_count) + '">' + f'{command_count:,}' + '</strong><span class="iw-detail">' + str(prefix_count) + ' Prefix <span aria-hidden="true">/</span> ' + str(slash_count) + ' Slash</span></div>'
        '</div>'
        + largest_department + top_servers_department +
        '<div class="iw-actions"><a class="button" href="' + invite_url + '" target="_blank" rel="noopener noreferrer">🐺 IronWolf einladen</a>'
        '<a class="button secondary" href="https://discord.gg/KDKs5WPgaC" target="_blank" rel="noopener noreferrer">💬 Support öffnen</a></div>'
        '<p class="iw-note">SYSTEM INFO · Werte werden live beim Laden der Seite ermittelt.</p>'
        '<script>(function(){var root=document.getElementById("ironwolf-status");if(!root||root.dataset.counted)return;root.dataset.counted="1";'
        'var reduce=window.matchMedia&&window.matchMedia("(prefers-reduced-motion: reduce)").matches;'
        'root.querySelectorAll(".iw-metric [data-count]").forEach(function(el){var target=Number(el.getAttribute("data-count"))||0;'
        'if(reduce||target===0){el.textContent=target.toLocaleString("en-US");return;}'
        'var start=performance.now(),duration=1050;function tick(now){var p=Math.min(1,(now-start)/duration);'
        'var eased=1-Math.pow(1-p,3);el.textContent=Math.round(target*eased).toLocaleString("en-US");'
        'if(p<1)requestAnimationFrame(tick);}requestAnimationFrame(tick);});'
        'var dept=document.getElementById("iw-largest-server-department");'
        'if(dept){var stat=dept.querySelector(".iw-dept-count");var played=false;function reveal(){if(played||!stat)return;played=true;dept.classList.add("is-visible");'
        'var target=Number(stat.getAttribute("data-count"))||0;if(reduce||target===0){stat.textContent=target.toLocaleString("en-US");return;}'
        'var start=performance.now(),duration=1500;function rise(now){var p=Math.min(1,(now-start)/duration);var eased=1-Math.pow(1-p,4);'
        'stat.textContent=Math.floor(target*eased).toLocaleString("en-US");if(p<1)requestAnimationFrame(rise);else stat.textContent=target.toLocaleString("en-US");}requestAnimationFrame(rise);}'
        'if("IntersectionObserver" in window){var observer=new IntersectionObserver(function(entries){entries.forEach(function(entry){if(entry.isIntersecting){reveal();observer.disconnect();}});},{threshold:.35});observer.observe(dept);}else{reveal();}}})();</script>'
        '</section>'
    )


@app.route("/language", methods=["POST"])
def set_dashboard_language():
    if not _csrf_ok():
        abort(400, "Security check failed. Please reload the page.")
    # Compatibility endpoint: the dashboard language is fixed to English.
    return redirect(request.referrer or url_for("index"))

@app.route("/copyright", methods=["GET"])
def copyright_page():
    body = """
<section class="card" style="max-width:900px;margin:32px auto;padding:clamp(22px,4vw,42px)">
  <span class="pill">IRONWOLF STUDIOS</span>
  <h1 style="margin-top:16px">Copyright &amp; Legal Information</h1>
  <p><strong>© 2026 IronWolf Studios. All rights reserved.</strong></p>
  <h2>Ownership and permitted use</h2>
  <p>Unless otherwise stated, the original IronWolf name and branding, website design and text, and original software and other materials made available by IronWolf Studios are protected by applicable copyright and other intellectual property laws.</p>
  <p>You may access and use the website and IronWolf services for their intended purposes. You may not copy, republish, redistribute, sell, modify, or commercially exploit IronWolf-owned materials without prior written permission, except where applicable law permits it.</p>
  <h2>Third-party materials</h2>
  <p>Discord and other third-party names, logos, trademarks, libraries, and materials belong to their respective owners. Their appearance does not imply endorsement or ownership by IronWolf Studios. Third-party services are governed by their own terms and policies.</p>
  <h2>Contact and permissions</h2>
  <p>For permission to use IronWolf-owned materials or to raise a rights-related question, contact the IronWolf team through our Discord server.</p>
  <a class="button" href="https://discord.gg/KDKs5WPgaC" target="_blank" rel="noopener noreferrer">💬 Join the IronWolf Discord</a>
  <p style="margin-top:24px"><a href="/">← Back to IronWolf</a></p>
  <p style="font-size:12px;color:var(--muted);margin-top:22px">This page provides general copyright information and is not legal advice. It does not replace a legally reviewed imprint, privacy policy, or terms of service where those are required.</p>
</section>
<style>
body:has(.iw-site-corner) .iw-site-corner{display:none!important}
</style>
"""
    return _render("Copyright & Legal Information", body)


@app.route("/")
def index():
    login = _require_login()
    if login:
        body = """<section class="card hero"><span class="pill">CONTROL CENTER</span><h1 style="margin-top:16px">Dein Server. Deine Regeln.</h1>
<p>Verwalte deine IronWolf-Server an einem Ort: Einstellungen, Befehle und Modulvorlagen.</p>
<div class="notice">🔐 Die Anmeldung erfolgt über Discord. Du kannst nur Server verwalten, auf denen du „Server verwalten“ oder Administrator-Rechte besitzt und auf denen der Bot online ist.</div>
<a class="button" href="/login">Sign in with Discord</a> <a class="button secondary" href="/server-promotion">Promote your Discord server</a> <a class="button secondary" href="https://github.com/kingsnowy14-cloud/the-isle-signin-bot/releases/download/desktop-latest/IronWolf-Setup.exe">⬇️ IronWolf für Windows herunterladen</a>
<div class="notice">Windows-App: Nach der Installation kann IronWolf beim Windows-Anmelden starten. Die Discord-Anmeldung bleibt weiterhin erforderlich.</div>
<div class="notice">✨ <strong>Premium costs €5 per year.</strong><br>🎁 Servers with more than <strong>10,000 human members (bots excluded)</strong> receive <strong>1 year of Premium for free</strong> when IronWolf is installed. The member count is verified automatically.<br>Fragen oder Nachrichten? <a href="https://discord.gg/KDKs5WPgaC" target="_blank" rel="noopener noreferrer">Join our Discord</a>.</div>
<h2>Was du hier machen kannst</h2><ul><li>Serverbezogene Einstellungen mit Formularen ändern</li><li>Prefix- und Slash-Befehle einzeln aktivieren/deaktivieren</li><li>Neue Python-Modulvorlagen erstellen und herunterladen</li></ul></section>"""
        if not _oauth_ready():
            body += '<div class="card"><h2>Einmalige Einrichtung nötig</h2><p>Setze in Railway die Variablen <code>DISCORD_CLIENT_ID</code>, <code>DISCORD_CLIENT_SECRET</code>, <code>DASHBOARD_REDIRECT_URI</code> und <code>DASHBOARD_SECRET_KEY</code>. Als Redirect URI muss exakt die öffentliche URL plus <code>/callback</code> in der Discord Developer Portal OAuth2-Einstellung stehen.</p></div>'
        body += _public_status_panel()
        body += '<section class="card"><h2>📜 Commands & Features</h2><p>After signing in with Discord, you can view and manage the available prefix and slash commands. Die Liste wird aus den tatsächlich geladenen Bot-Befehlen erstellt.</p><a class="button secondary" href="/login">Befehle im Dashboard öffnen →</a></section>'
        return _render("Control Center", body)
    try:
        guilds = _user_guilds()
    except (requests.RequestException, ValueError, KeyError):
        session.clear()
        return _render("Discord-Anmeldung", '<div class="card"><h1>Session Expired</h1><p>Please sign in again.</p><a class="button" href="/login">Erneut anmelden</a></div>', 401)
    cards = []
    invite_cards = []
    bot_client_id = _env("DISCORD_CLIENT_ID") or "1558547445187743804"
    for item in guilds:
        if not (int(item.get("permissions", "0")) & (MANAGE_GUILD | ADMINISTRATOR)):
            continue
        gid = str(item.get("id"))
        server_name = html.escape(str(item.get("name", "Server")))
        icon_hash = str(item.get("icon") or "").strip()
        icon_url = ""
        if icon_hash and gid.isdigit():
            icon_ext = "gif" if icon_hash.startswith("a_") else "png"
            icon_url = f"https://cdn.discordapp.com/icons/{gid}/{icon_hash}.{icon_ext}?size=128"
        if icon_url:
            server_avatar = (
                '<img src="' + html.escape(icon_url, quote=True) + '" alt="' + server_name +
                '" loading="eager" referrerpolicy="no-referrer" '
                'style="width:64px;height:64px;border-radius:18px;object-fit:cover;flex:0 0 64px">'
            )
        else:
            server_avatar = (
                '<div aria-hidden="true" style="width:64px;height:64px;border-radius:18px;'
                'display:grid;place-items:center;background:var(--surface-2,#263244);'
                'font-size:26px;flex:0 0 64px">' + html.escape((str(item.get("name") or "S")[:1]).upper()) + '</div>'
            )
        bot_guild = _bot.get_guild(int(gid)) if _bot else None
        if not bot_guild:
            invite_query = urlencode({"client_id": bot_client_id, "scope": "bot applications.commands", "permissions": "0", "guild_id": gid, "disable_guild_select": "true"})
            invite_url = "https://discord.com/oauth2/authorize?" + invite_query
            invite_cards.append(
                '<div class="card server-card"><div style="display:flex;align-items:center;gap:14px">' +
                server_avatar + '<div><span class="pill">BOT FEHLT</span><h2 style="margin:8px 0 0">' +
                server_name + '</h2></div></div><p class="muted">Lade IronWolf zuerst auf diesen Server ein. Danach kannst du die Module öffnen.</p>'
                '<a class="button" href="' + html.escape(invite_url, quote=True) + '" target="_blank" rel="noopener noreferrer">🤖 Bot jetzt einladen</a></div>'
            )
            continue
        cards.append(
            f'<a class="card server-card" style="display:block;text-decoration:none" href="/guild/{gid}">'
            '<div style="display:flex;align-items:center;gap:14px;margin-bottom:12px">' +
            server_avatar + '<div style="min-width:0"><span class="pill">● BOT VERBUNDEN</span>'
            '<h2 style="margin:8px 0 0;overflow-wrap:anywhere">' + server_name + '</h2></div></div>'
            '<p class="muted">Einstellungen, Befehle und Module verwalten</p><strong>Server öffnen ↗</strong></a>'
        )
    if not cards:
        invite_content = ''.join(invite_cards) or '<div class="notice">Du hast keinen Server mit Administrator- oder „Server verwalten“-Rechten gefunden. Bitte wähle beim Einladen einen Server aus, auf dem du diese Rechte besitzt.</div>'
        body = '<section class="card hero"><span class="pill">ERSTER SCHRITT</span><h1 style="margin-top:14px">IronWolf zuerst einladen</h1><p>Bevor du das Dashboard nutzen kannst, muss der Bot auf mindestens einem Server sein, den du verwalten darfst.</p><div class="notice">1. Wähle unten deinen Server. 2. Lade IronWolf ein. 3. Kehre hierher zurück und öffne anschließend das Dashboard.</div></section><h2>Server auswählen</h2><div class="grid">' + invite_content + '</div>'
        return _render("Bot einladen", body)
    body = '<section class="card hero"><span class="pill">WELCOME TO IRONWOLF</span><h1 style="margin-top:14px">Your Control Center 🐺</h1><p>Manage your connected Discord servers from one convenient interface.</p><div class="notice">✨ <strong>Premium costs €5 per year.</strong><br>🎁 Servers with more than <strong>10,000 human members (bots excluded)</strong> receive <strong>1 year of Premium for free</strong> when IronWolf is installed. The member count is verified automatically.<br><a href="https://discord.gg/KDKs5WPgaC" target="_blank" rel="noopener noreferrer">Join our Discord ↗</a></div><div class="grid"><div><h2>How it works</h2><ol><li>Select the server you want to manage below.</li><li>Under <strong>Settings</strong>, configure channels, roles, and server options.</li><li>Under <strong>Modules</strong>, enable or disable features for this server.</li><li>Open <strong>Commands</strong> to manage prefix and slash commands by category.</li><li>Use the <strong>Action Center</strong> for supported moderation actions.</li></ol></div><div><h2>Important notes</h2><ul><li>You need Administrator or Manage Server permissions.</li><li>The bot must be online on the server.</li><li>Changes to modules and commands apply only to the selected server.</li><li>Dangerous actions require additional confirmation and appropriate permissions.</li></ul></div></div></section><p><a class="button secondary" href="/server-promotion">📣 Promote your Discord server</a></p><h2>Your servers</h2><p class="muted">Select a server to open its settings.</p>'
    body += _public_status_panel()
    if str(session.get("user_id", "")) == PREMIUM_ADMIN_ID:
        body += '<p><a class="button" href="/premium">✨ Manage Premium →</a></p>'
    body += '<div class="grid">' + ("".join(cards) or '<div class="card">No matching servers found. Prüfe deine Discord-Rechte und ob IronWolf auf dem Server ist.</div>') + '</div>'
    return _render("Deine Server", body)




_SERVER_PROMOTION_LOCK = threading.Lock()
_SERVER_PROMOTION_PINNED_GUILD = "1558583861519056979"


def _server_promotion_read():
    store = data_path("server_promotions.json")
    try:
        payload = json.loads(store.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _server_promotion_write(records):
    store = data_path("server_promotions.json")
    temp = store.with_suffix(".tmp")
    temp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, store)


def _server_promotion_discord_profile(guild_id, guild, oauth_profile=None, invite_url=""):
    """Build a directory snapshot, preferring Discord's canonical profile data."""
    oauth_profile = oauth_profile if isinstance(oauth_profile, dict) else {}
    api_profile = {}
    token = getattr(getattr(_bot, "http", None), "token", None) if _bot else None

    # First try the authenticated guild endpoint.
    if token:
        try:
            response = requests.get(
                "https://discord.com/api/v10/guilds/" + str(guild_id) + "?with_counts=true",
                headers={"Authorization": "Bot " + str(token)},
                timeout=5,
            )
            if response.status_code == 200:
                payload = response.json()
                if isinstance(payload, dict):
                    api_profile = payload
            else:
                print("[SERVER PROMOTION] Discord guild profile returned HTTP %s for %s" % (response.status_code, guild_id), flush=True)
        except (requests.RequestException, ValueError) as exc:
            print("[SERVER PROMOTION] Discord guild profile request failed for %s: %s" % (guild_id, exc), flush=True)

    # The invite preview endpoint also exposes the public guild profile and works
    # without bot authorization. This is especially useful for older listings.
    if invite_url and not (api_profile.get("icon") and api_profile.get("description")):
        try:
            parsed = urlparse(str(invite_url))
            invite_code = (parsed.path or "").strip("/").split("/")[-1]
            if invite_code and re.fullmatch(r"[A-Za-z0-9-]{2,100}", invite_code):
                response = requests.get(
                    "https://discord.com/api/v10/invites/" + invite_code + "?with_counts=true&with_expiration=true",
                    timeout=5,
                )
                if response.status_code == 200:
                    invite_payload = response.json()
                    invite_guild = invite_payload.get("guild") if isinstance(invite_payload, dict) else None
                    if isinstance(invite_guild, dict) and str(invite_guild.get("id", guild_id)) == str(guild_id):
                        for key, value in invite_guild.items():
                            if value not in (None, "", [], 0) and not api_profile.get(key):
                                api_profile[key] = value
                else:
                    print("[SERVER PROMOTION] Discord invite profile returned HTTP %s for %s" % (response.status_code, guild_id), flush=True)
        except (requests.RequestException, ValueError) as exc:
            print("[SERVER PROMOTION] Discord invite profile request failed for %s: %s" % (guild_id, exc), flush=True)

    icon_hash = str(api_profile.get("icon") or oauth_profile.get("icon") or getattr(getattr(guild, "icon", None), "key", "") or "")
    banner_hash = str(api_profile.get("banner") or oauth_profile.get("banner") or "")
    icon_ext = "gif" if icon_hash.startswith("a_") else "png"
    banner_ext = "gif" if banner_hash.startswith("a_") else "png"
    icon_url = ("https://cdn.discordapp.com/icons/" + str(guild_id) + "/" + icon_hash + "." + icon_ext + "?size=256") if re.fullmatch(r"[A-Za-z0-9_]+", icon_hash) else ""
    banner_url = ("https://cdn.discordapp.com/banners/" + str(guild_id) + "/" + banner_hash + "." + banner_ext + "?size=1024") if re.fullmatch(r"[A-Za-z0-9_]+", banner_hash) else ""
    if not icon_url and getattr(guild, "icon", None):
        icon_url = guild.icon.url
    if not banner_url:
        banner_asset = getattr(guild, "banner", None) or getattr(guild, "splash", None)
        banner_url = banner_asset.url if banner_asset else ""
    features = api_profile.get("features") or oauth_profile.get("features") or getattr(guild, "features", []) or []
    member_count = api_profile.get("approximate_member_count") or oauth_profile.get("approximate_member_count") or getattr(guild, "member_count", 0) or 0
    return {
        "icon_url": icon_url,
        "icon_hash": icon_hash,
        "banner_url": banner_url,
        "description": str(api_profile.get("description") or oauth_profile.get("description") or getattr(guild, "description", "") or "")[:4096],
        "features": list(features)[:50],
        "member_count": int(member_count),
    }


@app.route("/server-promotion", methods=["GET", "POST"])
def server_promotion_directory():
    login = _require_login()
    if login:
        return login

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "Security check failed. Please reload the page.")
        action = str(request.form.get("action", "add")).strip().lower()
        guild_id = str(request.form.get("guild_id", "")).strip()
        if action == "delete":
            if not re.fullmatch(r"\d{17,20}", guild_id):
                abort(400, "Please select a valid Discord server.")
            actor_id = str(session.get("user_id", ""))
            is_website_admin = actor_id == "1493110334280564807"
            with _SERVER_PROMOTION_LOCK:
                records = _server_promotion_read()
                record = records.get(guild_id)
                if not isinstance(record, dict):
                    abort(404, "This server is not registered in the directory.")
                is_submitter = str(record.get("owner_id", "")) == actor_id and bool(actor_id)
                if not (is_website_admin or is_submitter):
                    abort(403, "Only the website administrator or the user who added this server can remove it.")
                records.pop(guild_id, None)
                _server_promotion_write(records)
            return redirect(url_for("server_promotion_directory", deleted="1"))
        if action != "add":
            abort(400, "Invalid action.")
        invite_url = str(request.form.get("invite_url", "")).strip()
        advert_text = str(request.form.get("advert_text", "")).strip()[:1200]
        category = str(request.form.get("category", "Other")).strip()
        allowed_categories = {"Gaming", "Community", "Roleplay", "Social", "Support", "Other"}
        if category not in allowed_categories:
            category = "Other"
        if not re.fullmatch(r"\d{17,20}", guild_id):
            abort(400, "Please select a valid Discord server.")
        parsed = urlparse(invite_url)
        valid_host = (parsed.hostname or "").lower() in {"discord.gg", "discord.com", "www.discord.com", "discordapp.com", "www.discordapp.com"}
        valid_path = bool(re.fullmatch(r"/(?:invite/)?[A-Za-z0-9-]{2,100}/?", parsed.path or ""))
        if parsed.scheme != "https" or not valid_host or not valid_path or parsed.username or parsed.password:
            abort(400, "Enter a valid HTTPS Discord invite link.")
        try:
            oauth_guild = next((item for item in _user_guilds() if str(item.get("id")) == guild_id), {})
            permitted = bool(int(oauth_guild.get("permissions", "0")) & (MANAGE_GUILD | ADMINISTRATOR))
        except (TypeError, ValueError):
            oauth_guild = {}
            permitted = False
        guild = _bot.get_guild(int(guild_id)) if permitted and _bot else None
        if not permitted or guild is None:
            abort(403, "You need Manage Server permission, and IronWolf must already be on that server.")
        # Pull the canonical Discord guild profile; OAuth and gateway data are fallbacks.
        with _SERVER_PROMOTION_LOCK:
            records = _server_promotion_read()
            if isinstance(records.get(guild_id), dict):
                return redirect(url_for("server_promotion_directory", duplicate="1"))
        profile_snapshot = _server_promotion_discord_profile(guild_id, guild, oauth_guild, invite_url)
        with _SERVER_PROMOTION_LOCK:
            records = _server_promotion_read()
            # Re-check while holding the write lock so simultaneous submissions cannot overwrite each other.
            if isinstance(records.get(guild_id), dict):
                return redirect(url_for("server_promotion_directory", duplicate="1"))
            existing = {}
            records[guild_id] = {
                "guild_id": guild_id, "guild_name": guild.name, "invite_url": invite_url,
                "advert_text": advert_text, "category": category, "profile": profile_snapshot,
                "profile_synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "profile_source_version": 2,
                "owner_id": str(existing.get("owner_id") or session.get("user_id", "")),
                "registered_at": existing.get("registered_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            _server_promotion_write(records)
        return redirect(url_for("server_promotion_directory", saved="1"))

    try:
        user_guilds = _user_guilds()
    except (requests.RequestException, ValueError, KeyError):
        user_guilds = []
    manageable = []
    for item in user_guilds:
        try:
            allowed = int(item.get("permissions", "0")) & (MANAGE_GUILD | ADMINISTRATOR)
            guild_id = str(item.get("id", ""))
            guild = _bot.get_guild(int(guild_id)) if _bot and allowed and guild_id.isdigit() else None
        except (TypeError, ValueError):
            continue
        if allowed and guild is not None:
            manageable.append((guild_id, guild.name))

    with _SERVER_PROMOTION_LOCK:
        records = _server_promotion_read()
    listed = []
    for guild_id, record in records.items():
        guild = _bot.get_guild(int(guild_id)) if _bot and str(guild_id).isdigit() else None
        if guild is None:
            continue
        listed.append((str(guild_id), record, guild))

    # Refresh every advertised server from Discord's canonical guild endpoint.
    # Cache snapshots for ten minutes to avoid repeated API calls per page view.
    oauth_by_id = {str(item.get("id")): item for item in user_guilds if isinstance(item, dict)}
    profiles_changed = False
    now = datetime.now(timezone.utc)
    for existing_id, existing_record, existing_guild in listed:
        synced_at = str(existing_record.get("profile_synced_at") or "")
        # Force one refresh after profile-source changes, then keep the ten-minute cache.
        saved_profile = existing_record.get("profile") if isinstance(existing_record.get("profile"), dict) else {}
        # Keep retrying older listings that still have no imported Discord icon.
        needs_source_refresh = existing_record.get("profile_source_version") != 3 or not saved_profile.get("icon_hash") or not saved_profile.get("icon_url")
        try:
            last_sync = datetime.fromisoformat(synced_at.replace("Z", "+00:00"))
            is_stale = (now - last_sync).total_seconds() >= 600
        except (TypeError, ValueError):
            is_stale = True
        if not (needs_source_refresh or is_stale):
            continue
        existing_record["profile"] = _server_promotion_discord_profile(
            existing_id, existing_guild, oauth_by_id.get(existing_id, {}), existing_record.get("invite_url", "")
        )
        existing_record["profile_synced_at"] = now.isoformat(timespec="seconds")
        existing_record["profile_source_version"] = 3
        profiles_changed = True
    if profiles_changed:
        with _SERVER_PROMOTION_LOCK:
            _server_promotion_write(records)

    def _promotion_member_total(entry):
        record = entry[1]
        guild = entry[2]
        profile = record.get("profile") if isinstance(record.get("profile"), dict) else {}
        try:
            return int(profile.get("member_count") or getattr(guild, "member_count", 0) or 0)
        except (TypeError, ValueError):
            return int(getattr(guild, "member_count", 0) or 0)

    # Keep the requested server pinned; rank every other listing by member count.
    listed.sort(key=lambda entry: (0 if entry[0] == _SERVER_PROMOTION_PINNED_GUILD else 1, -_promotion_member_total(entry)))

    cards = []
    for guild_id, record, guild in listed:
        profile = record.get("profile") if isinstance(record.get("profile"), dict) else {}
        # Prefer the refreshed canonical profile; use gateway and OAuth data as fallbacks.
        # The connected Discord guild object is the freshest source for the icon.
        # Older saved snapshots can contain an outdated CDN URL, so never let them
        # override the current gateway asset for any advertised server.
        live_guild_icon = getattr(guild, "icon", None)
        live_icon = live_guild_icon.url if live_guild_icon else ""
        live_icon_hash = str(getattr(live_guild_icon, "key", "") or "").strip()
        oauth_profile = oauth_by_id.get(guild_id, {})
        oauth_icon_hash = str(oauth_profile.get("icon") or "").strip()
        profile_icon_hash = str(profile.get("icon_hash") or "").strip()
        icon_hash = live_icon_hash or profile_icon_hash or oauth_icon_hash
        icon_ext = "gif" if icon_hash.startswith("a_") else "png"
        hash_icon_url = (
            "https://cdn.discordapp.com/icons/" + guild_id + "/" + icon_hash + "." + icon_ext + "?size=256"
            if re.fullmatch(r"[A-Za-z0-9_]+", icon_hash) else ""
        )
        # Prefer the live Asset URL (discord.py chooses the correct CDN format),
        # then fall back to the refreshed snapshot/hash for older Discord data.
        icon = str(live_icon or profile.get("icon_url") or hash_icon_url or "")
        icon_fallback = (
            "https://media.discordapp.net/icons/" + guild_id + "/" + icon_hash + "." + icon_ext + "?size=256"
            if re.fullmatch(r"[A-Za-z0-9_]+", icon_hash) else ""
        )
        banner_asset = getattr(guild, "banner", None) or getattr(guild, "splash", None)
        banner = str(profile.get("banner_url") or (banner_asset.url if banner_asset else ""))
        icon_html = (
            '<img class="promotion-avatar" src="' + html.escape(icon, quote=True) +
            '" data-fallback-src="' + html.escape(icon_fallback, quote=True) + '" alt="' + html.escape(guild.name, quote=True) + ' icon" loading="eager" decoding="async" onerror="if(this.dataset.fallbackSrc&&this.src!==this.dataset.fallbackSrc){this.src=this.dataset.fallbackSrc;this.dataset.fallbackSrc=\'\';}else{this.outerHTML=\'<div class=&quot;promotion-avatar promotion-avatar-fallback&quot;>🐺</div>\'}">'
            if icon else '<div class="promotion-avatar promotion-avatar-fallback">🐺</div>'
        )
        banner_html = (
            '<img class="promotion-banner" src="' + html.escape(banner, quote=True) + '" alt="" loading="lazy" decoding="async">'
            if banner else '<div class="promotion-banner promotion-banner-fallback"></div>'
        )
        profile_icon_html = (
            '<img class="promotion-profile-avatar" src="' + html.escape(icon, quote=True) + '" data-fallback-src="' + html.escape(icon_fallback, quote=True) + '" alt="' + html.escape(guild.name, quote=True) + ' server icon" loading="eager" decoding="async" onerror="if(this.dataset.fallbackSrc&&this.src!==this.dataset.fallbackSrc){this.src=this.dataset.fallbackSrc;this.dataset.fallbackSrc=\'\';}else{this.outerHTML=\'<div class=&quot;promotion-profile-avatar promotion-avatar-fallback&quot;>🐺</div>\'}">'
            if icon else '<div class="promotion-profile-avatar promotion-avatar-fallback" aria-hidden="true">🐺</div>'
        )
        profile_banner_html = (
            '<img class="promotion-profile-banner" src="' + html.escape(banner, quote=True) + '" alt="" loading="lazy" decoding="async">'
            if banner else '<div class="promotion-profile-banner promotion-banner-fallback" aria-hidden="true"></div>'
        )
        pinned = '<span class="promotion-featured">⭐ FEATURED</span>' if guild_id == _SERVER_PROMOTION_PINNED_GUILD else ""
        profile_description = str(profile.get("description") or getattr(guild, "description", "") or "")
        description = html.escape(profile_description or "This server has not added a public Discord description yet.")
        advert = html.escape(str(record.get("advert_text", "") or ""))
        category = str(record.get("category", "Other"))
        if category not in {"Gaming", "Community", "Roleplay", "Social", "Support", "Other"}:
            category = "Other"
        profile_features = profile.get("features") or getattr(guild, "features", []) or []
        features = ", ".join(str(value).replace("_", " ").title() for value in profile_features[:8]) or "No public server features"
        searchable = html.escape(" ".join((guild.name, profile_description, str(record.get("advert_text", "") or ""), category, features)).casefold(), quote=True)
        created = getattr(guild, "created_at", None)
        created_label = created.strftime("%B %d, %Y") if created else "Not available"
        member_count = str(int(profile.get("member_count") or getattr(guild, "member_count", 0) or 0))
        is_owner = str(session.get("user_id", "")) == "1493110334280564807" or str(record.get("owner_id", "")) == str(session.get("user_id", ""))
        delete_form = (
            '<form class="promotion-delete-form" method="post" onsubmit="return confirm(&quot;Remove this server from the directory?&quot;)">' +
            _csrf_field() + '<input type="hidden" name="action" value="delete">' +
            '<input type="hidden" name="guild_id" value="' + html.escape(guild_id, quote=True) +
            '"><button class="promotion-delete" type="submit">Remove listing</button></form>'
            if is_owner else ""
        )
        cards.append(
            '<article class="promotion-card" id="promotion-server-' + html.escape(guild_id, quote=True) + '" data-search="' + searchable + '" data-category="' + html.escape(category, quote=True) + '"><details class="promotion-details">'
            '<summary class="promotion-summary">'
            + banner_html + '<div class="promotion-card-main">' + icon_html +
            '<div class="promotion-card-heading"><div class="promotion-badges">' + pinned +
            '<span class="promotion-connected">● IRONWOLF</span><span class="promotion-category">' + html.escape(category) + '</span></div><h2>' +
            html.escape(guild.name) + '</h2><p class="promotion-members">👥 ' + member_count +
            ' members</p></div></div><span class="promotion-open">View server <span aria-hidden="true">⌄</span></span>'
            '</summary><div class="promotion-expanded">'
            '<div class="promotion-profile">' + profile_banner_html + '<div class="promotion-profile-head">' + profile_icon_html + '<div class="promotion-profile-title"><div class="promotion-badges">' + pinned + '<span class="promotion-category">' + html.escape(category) + '</span></div><h3>' + html.escape(guild.name) + '</h3><span>' + member_count + ' members</span></div></div></div>'
            '<div class="promotion-about"><strong>About this server</strong><p>' + description + '</p></div>'
            + ('<div class="promotion-ad"><strong>📣 Server advertisement</strong><p>' + advert + '</p></div>' if advert else '<p class="promotion-no-ad">This server has not added an advertisement yet.</p>')
            + '<div class="promotion-meta"><span><small>CREATED</small><strong>' + html.escape(created_label) +
            '</strong></span><span><small>MEMBERS</small><strong>' + member_count +
            '</strong></span></div>'
            + ('<div class="promotion-features"><strong>Server features</strong><p>' + html.escape(features) + '</p></div>' if features != "No public server features" else '')
            + '<div class="promotion-card-actions"><a class="button promotion-join" href="' +
            html.escape(record.get("invite_url", ""), quote=True) +
            '" target="_blank" rel="noopener noreferrer">Join Discord <span aria-hidden="true">↗</span></a>'
            + delete_form + '</div></div></details></article>'
        )

    options = ['<option value="">Choose a server…</option>']
    for guild_id, guild_name in sorted(manageable, key=lambda item: item[1].casefold()):
        options.append('<option value="' + html.escape(guild_id, quote=True) + '">' + html.escape(guild_name) + '</option>')
    notice = ('<div class="notice">This server is already published. Remove its listing first before publishing it again.</div>' if request.args.get("duplicate") == "1" else ('<div class="notice">Your server has been added to the directory.</div>' if request.args.get("saved") == "1" else ('<div class="notice">Your server has been removed from the directory. You can publish it again now.</div>' if request.args.get("deleted") == "1" else "")))
    if manageable:
        add_form = (
            '<section class="card promotion-add"><div class="promotion-form-heading"><span class="promotion-form-icon">✦</span><div><span class="promotion-kicker">SERVER SUBMISSION</span><h2>List your community</h2><p class="muted">Your real Discord profile, icon and banner are imported automatically.</p></div></div>'
            + '<form method="post" class="promotion-submit-form">' + _csrf_field()
            + '<div class="promotion-form-section"><h3>01 · Server details</h3><div class="promotion-form-grid"><div class="promotion-field promotion-field-wide"><label for="promotion-guild">Discord server</label><select id="promotion-guild" name="guild_id" required>' + "".join(options) + '</select></div>'
            + '<div class="promotion-field"><label for="promotion-category">Category</label><select id="promotion-category" name="category"><option>Gaming</option><option>Community</option><option>Roleplay</option><option>Social</option><option>Support</option><option selected>Other</option></select></div>'
            + '<div class="promotion-field"><label for="promotion-invite">Discord invite link</label><input id="promotion-invite" name="invite_url" type="url" placeholder="https://discord.gg/your-invite" required maxlength="300"></div></div></div>'
            + '<div class="promotion-form-section"><h3>02 · Your advertisement</h3><p class="muted">This text appears on your public server profile.</p><div class="promotion-field"><label for="promotion-advert">Advertisement <span class="muted">· optional · max. 1,200 characters</span></label><textarea id="promotion-advert" name="advert_text" rows="5" maxlength="1200" placeholder="What can members do here? What makes your community special?"></textarea><div class="promotion-char-hint">Keep it clear, welcoming and easy to scan.</div></div></div>'
            + '<div class="promotion-submit-footer"><span class="muted">Your server is published only after submission.</span><button type="submit">Publish server listing →</button></div></form></section>'
        )
    else:
        add_form = '<div class="notice">No eligible servers found. Invite IronWolf to your server first, then return here with Manage Server or Administrator permission.</div>'
    directory = (
        '<style>'
        '.promotion-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:16px;margin:22px 0;align-items:start}'
        '.promotion-add{padding:24px!important;margin:22px 0!important;border:1px solid rgba(100,145,230,.3)!important;background:linear-gradient(145deg,rgba(65,105,170,.10),rgba(40,55,80,.04))!important}.promotion-form-heading{display:flex;gap:14px;padding-bottom:18px;border-bottom:1px solid var(--border,#334155)}.promotion-form-icon{display:grid;place-items:center;flex:0 0 42px;height:42px;border-radius:12px;background:rgba(95,145,230,.17);color:#8fb4ff;font-size:23px}.promotion-kicker{font-size:10px;font-weight:800;letter-spacing:.13em;color:#82aaff}.promotion-form-heading h2{margin:4px 0;font-size:22px}.promotion-form-heading p{margin:0}.promotion-submit-form{display:grid;gap:18px;margin-top:18px}.promotion-form-section{display:grid;gap:8px}.promotion-form-section h3{margin:0;font-size:14px}.promotion-form-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.promotion-field{display:grid;gap:6px;min-width:0}.promotion-field-wide{grid-column:1/-1}.promotion-field label{font-size:12px;font-weight:700}.promotion-field input,.promotion-field select,.promotion-field textarea{width:100%;min-width:0;box-sizing:border-box}.promotion-field textarea{min-height:120px;resize:vertical}.promotion-char-hint{font-size:11px;color:var(--muted,#aab4c3)}.promotion-submit-footer{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding-top:16px;border-top:1px solid var(--border,#334155)}.promotion-submit-footer button{min-height:42px;padding:10px 18px;border-radius:10px;font-weight:750;background:linear-gradient(135deg,#477fe8,#315fc0)!important;color:#fff!important}'
        '.promotion-card{min-width:0;overflow:hidden;border:1px solid var(--border,#334155);border-radius:16px;background:var(--surface,rgba(30,40,58,.92));box-shadow:0 8px 24px rgba(0,0,0,.13);transition:transform .18s ease,border-color .18s ease,box-shadow .18s ease}'
        '.promotion-card:hover{transform:translateY(-3px);border-color:rgba(100,145,230,.65);box-shadow:0 14px 30px rgba(0,0,0,.2)}'
        '.promotion-details{min-width:0}.promotion-summary{position:relative;display:block;cursor:pointer;list-style:none;padding-bottom:15px}.promotion-summary::-webkit-details-marker{display:none}.promotion-summary:focus-visible{outline:2px solid #6d9cff;outline-offset:-3px;border-radius:14px}'
        '.promotion-banner{display:block;width:100%;height:104px;object-fit:cover;object-position:center 40%;background:linear-gradient(120deg,#263a5c,#45618b 55%,#202c42)}.promotion-banner-fallback{background:radial-gradient(circle at 75% 20%,rgba(115,155,230,.55),transparent 40%),linear-gradient(120deg,#18243a,#354c70)}.promotion-profile{overflow:hidden;border:1px solid var(--border,#334155);border-radius:13px;background:rgba(127,127,127,.035)}.promotion-profile-banner{display:block;width:100%;height:190px;object-fit:cover;object-position:center 40%;background:linear-gradient(120deg,#263a5c,#45618b 55%,#202c42)}.promotion-profile-head{display:flex;align-items:flex-end;gap:13px;position:relative;margin:-42px 15px 13px}.promotion-profile-avatar{flex:0 0 88px;width:88px;height:88px;box-sizing:border-box;object-fit:cover;border-radius:22px;border:5px solid var(--surface,#202938);background:#263449}.promotion-profile-title{min-width:0;padding-bottom:5px}.promotion-profile-title h3{font-size:19px;line-height:1.2;margin:5px 0 3px;overflow-wrap:anywhere}.promotion-profile-title>span{font-size:12px;color:var(--muted,#aab4c3)}'
        '.promotion-card-main{display:flex;align-items:flex-end;gap:10px;padding:0 12px;margin-top:-30px;position:relative}.promotion-avatar{flex:0 0 62px;width:62px;height:62px;box-sizing:border-box;object-fit:cover;border-radius:18px;border:4px solid var(--surface,#202938);background:#263449}.promotion-avatar-fallback{display:grid;place-items:center;font-size:27px;color:#fff}'
        '.promotion-card-heading{min-width:0;flex:1;padding-bottom:3px}.promotion-card-heading h2{font-size:16px;line-height:1.25;margin:7px 0 3px;overflow-wrap:anywhere}.promotion-badges{display:flex;flex-wrap:wrap;gap:5px;align-items:center}.promotion-featured,.promotion-connected{font-size:9px;line-height:1.5;font-weight:750;letter-spacing:.04em;border-radius:5px;padding:3px 6px;background:rgba(100,145,230,.15);color:var(--text,#dbe7ff)}.promotion-featured{background:rgba(242,190,90,.16);color:#e8bd68}.promotion-category{font-size:9px;padding:3px 6px;border-radius:5px;background:rgba(90,190,160,.13);color:#78cdb5}.promotion-members{font-size:11px;color:var(--muted,#aab4c3);margin:0}.promotion-open{display:flex;justify-content:space-between;align-items:center;margin:12px 12px 0;padding-top:10px;border-top:1px solid var(--border,#334155);font-size:12px;font-weight:650;color:var(--muted,#aab4c3)}.promotion-details[open] .promotion-open span{transform:rotate(180deg)}'
        '.promotion-expanded{padding:0 12px 13px;display:grid;gap:11px;line-height:1.5}.promotion-about,.promotion-features{font-size:12px}.promotion-about p,.promotion-features p{margin:4px 0 0;color:var(--muted,#aab4c3);overflow-wrap:anywhere}.promotion-ad{padding:11px;border-radius:10px;background:rgba(90,130,190,.12);border:1px solid rgba(120,160,220,.2);font-size:12px}.promotion-ad p{white-space:pre-wrap;margin:5px 0 0;overflow-wrap:anywhere}.promotion-no-ad{font-size:11px;color:var(--muted,#aab4c3);margin:0}'
        '.promotion-meta{display:grid;grid-template-columns:1fr 1fr;gap:8px;padding:9px;border:1px solid var(--border,#334155);border-radius:10px;background:rgba(127,127,127,.05)}.promotion-meta span{display:grid;gap:3px;min-width:0}.promotion-meta small{font-size:9px;letter-spacing:.07em;color:var(--muted,#aab4c3)}.promotion-meta strong{font-size:11px;overflow-wrap:anywhere}'
        '.promotion-card-actions{display:grid;grid-template-columns:1fr;gap:8px;padding-top:10px;border-top:1px solid var(--border,#334155)}.promotion-card-actions form{margin:0!important}.promotion-card-actions .button,.promotion-card-actions button{width:100%;min-height:38px;box-sizing:border-box;display:flex;align-items:center;justify-content:center;gap:7px;margin:0!important;padding:8px 10px;border-radius:9px;font-size:12px;font-weight:700;text-decoration:none;line-height:1.2}.promotion-join{background:linear-gradient(135deg,#477fe8,#315fc0)!important;color:#fff!important;border:1px solid rgba(255,255,255,.14)!important}.promotion-join:hover{filter:brightness(1.1)}.promotion-delete{background:rgba(239,119,119,.07)!important;color:#ef7777!important;border:1px solid rgba(239,119,119,.4)!important;cursor:pointer}.promotion-delete:hover{background:rgba(239,119,119,.16)!important}.promotion-add textarea{min-height:110px}.promotion-filters{display:grid;grid-template-columns:minmax(220px,2fr) minmax(160px,1fr);gap:10px;margin:18px 0}.promotion-filters input,.promotion-filters select{width:100%;min-width:0;box-sizing:border-box}.promotion-empty{display:none;margin:12px 0}@media(max-width:520px){.promotion-filters{grid-template-columns:1fr}}'
        '.promotion-directory{margin-top:30px}.promotion-directory-heading{display:flex;align-items:end;justify-content:space-between;gap:16px;flex-wrap:wrap}.promotion-directory-heading h2{font-size:24px;margin:5px 0}.promotion-directory-heading p{margin:0;max-width:680px}.promotion-filters{padding:12px;border:1px solid var(--border,#334155);border-radius:13px;background:rgba(127,127,127,.035)}'
        '@media(max-width:760px){.promotion-form-grid{grid-template-columns:1fr}.promotion-field-wide{grid-column:auto}.promotion-add{padding:17px!important}.promotion-submit-footer{align-items:stretch}.promotion-submit-footer button{width:100%}}'
        '@media(max-width:1500px){.promotion-grid{grid-template-columns:repeat(4,minmax(0,1fr))}}'
        '@media(max-width:1150px){.promotion-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}'
        '@media(max-width:820px){.promotion-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}}'
        '@media(max-width:520px){.promotion-grid{grid-template-columns:1fr}.promotion-banner{height:125px}.promotion-profile-banner{height:145px}.promotion-profile-avatar{flex-basis:72px;width:72px;height:72px;border-radius:18px}.promotion-profile-head{margin-top:-34px;gap:10px}.promotion-profile-title h3{font-size:16px}}'
        '.promotion-grid{grid-template-columns:repeat(4,minmax(0,1fr));gap:18px;margin:24px 0}.promotion-card{background:linear-gradient(160deg,#17182b 0%,#101322 100%);border:1px solid rgba(139,92,246,.22);border-radius:18px;box-shadow:0 12px 30px rgba(0,0,0,.24)}.promotion-card:hover{border-color:rgba(139,92,246,.72);box-shadow:0 18px 38px rgba(56,25,120,.28)}.promotion-banner{height:132px;background:linear-gradient(135deg,#25134d,#171e3c 55%,#111827)}.promotion-avatar,.promotion-profile-avatar{background:#21143f;border-color:#17182b}.promotion-profile{background:#111426;border-color:rgba(139,92,246,.3);border-radius:16px}.promotion-profile-banner{height:220px;background:linear-gradient(135deg,#35156c,#18254d 55%,#101322)}.promotion-profile-avatar{border-color:#111426;box-shadow:0 0 0 2px rgba(139,92,246,.65)}.promotion-category{background:rgba(139,92,246,.18);color:#c4b5fd}.promotion-connected{background:rgba(34,197,94,.12);color:#86efac}.promotion-featured{background:rgba(245,158,11,.16);color:#fcd34d}.promotion-open{color:#c4b5fd}.promotion-join{background:linear-gradient(135deg,#6d28d9,#4f1fb8)!important;border-color:rgba(196,181,253,.28)!important}.promotion-add{background:linear-gradient(145deg,rgba(76,29,149,.22),rgba(17,19,37,.9))!important;border:1px solid rgba(139,92,246,.35)!important;border-radius:18px}.promotion-form-icon{background:rgba(139,92,246,.2);color:#c4b5fd}.promotion-kicker{color:#c4b5fd}.promotion-submit-footer button{background:linear-gradient(135deg,#6d28d9,#4f1fb8)!important}.promotion-filters{background:rgba(17,19,37,.82);border-color:rgba(139,92,246,.22);border-radius:15px;padding:14px}.promotion-directory-heading h2{font-size:28px;letter-spacing:-.03em}.promotion-directory{color:#eef0ff}.promotion-directory-heading{align-items:center;padding:22px 24px;border:1px solid rgba(139,92,246,.24);border-radius:20px;background:radial-gradient(ellipse at 8% 0%,rgba(124,58,237,.25),transparent 58%),linear-gradient(120deg,#17152b,#101322);}.promotion-directory-heading h2{font-size:clamp(27px,3vw,38px);letter-spacing:-.04em;margin:8px 0}.promotion-directory-heading p{max-width:650px;line-height:1.6}.promotion-filters{display:grid;grid-template-columns:minmax(0,1fr) 220px;gap:12px;margin:18px 0 24px;padding:14px;border:1px solid rgba(139,92,246,.28);border-radius:16px;background:linear-gradient(120deg,rgba(30,25,55,.96),rgba(17,19,37,.96));box-shadow:0 12px 30px rgba(0,0,0,.18)}.promotion-search-wrap{display:flex;align-items:center;gap:10px;min-width:0;padding:0 14px;border:1px solid rgba(167,139,250,.25);border-radius:11px;background:#0d1020;color:#c4b5fd;font-size:23px}.promotion-search-wrap input{width:100%;min-width:0;border:0!important;outline:0!important;background:transparent!important;color:#f4f2ff!important;box-shadow:none!important;padding:13px 0!important;font-size:14px}.promotion-search-wrap:focus-within{border-color:#9b7afa;box-shadow:0 0 0 3px rgba(139,92,246,.14)}.promotion-filters select{border:1px solid rgba(167,139,250,.25)!important;border-radius:11px!important;background:#0d1020!important;color:#f4f2ff!important;padding:12px!important}.promotion-members{color:#b8bdd5}.promotion-about p,.promotion-features p{color:#c5c9df}@media(max-width:1500px){.promotion-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}@media(max-width:1050px){.promotion-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:620px){.promotion-grid{grid-template-columns:1fr}.promotion-banner{height:145px}.promotion-profile-banner{height:165px}.promotion-directory-heading{padding:18px!important}.promotion-filters{grid-template-columns:1fr}.promotion-filters select{width:100%}}'
        '.promotion-details[open]>.promotion-summary{display:none}'
        '</style>'
        '<section class="promotion-directory"><div class="promotion-directory-heading"><div><span class="promotion-kicker">FIND YOUR PEOPLE</span><h2>Discover your next community</h2><p class="muted">Search by server name, interests, description or advertisement. Open any community to explore its full Discord profile.</p></div><span class="pill">' + str(len(cards)) + ' REGISTERED SERVERS</span></div>'
        + ('<div class="promotion-filters"><label class="promotion-search-wrap"><span aria-hidden="true">⌕</span><input id="promotion-search" type="search" placeholder="Search communities, games, topics…" aria-label="Search communities"></label><select id="promotion-category-filter" aria-label="Filter by category"><option value="">All categories</option>' + ''.join('<option value="' + value + '">' + value + '</option>' for value in ("Gaming", "Community", "Roleplay", "Social", "Support", "Other")) + '</select></div><div class="promotion-grid" id="promotion-grid">' + "".join(cards) + '</div><p class="muted promotion-empty" id="promotion-empty">No servers match your search.</p>' if cards else '<div class="card">No servers have registered yet. Be the first to add yours.</div>')
        + ('<script>(function(){const q=document.getElementById("promotion-search"),f=document.getElementById("promotion-category-filter"),grid=document.getElementById("promotion-grid"),empty=document.getElementById("promotion-empty");if(!q||!f||!grid)return;function filter(){const term=q.value.trim().toLocaleLowerCase();const category=f.value;let visible=0;grid.querySelectorAll(".promotion-card").forEach(card=>{const show=(!term||card.dataset.search.includes(term))&&(!category||card.dataset.category===category);card.hidden=!show;if(show)visible++;});if(empty)empty.style.display=visible?"none":"block";}q.addEventListener("input",filter);f.addEventListener("change",filter);})();</script>' if cards else '')
        + '</section>'
    )
    body = '<section class="card hero"><span class="pill">IRONWOLF COMMUNITY</span><h1 style="margin-top:14px">Promote your Discord server</h1><p>Add your community to the IronWolf server directory. You choose the invite link and advertisement text, and your server is listed only with your approval.</p>' + notice + '</section>' + add_form + directory
    return _render("Discord Server Directory", body)


@app.route("/feedback", methods=["GET", "POST"])
def anonymous_feedback():
    feedback_file = data_path("website_feedback.json")
    try:
        entries = json.loads(feedback_file.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            entries = []
    except (OSError, json.JSONDecodeError):
        entries = []
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "Security check failed. Please reload the page.")
        rating = request.form.get("rating", "")
        category = request.form.get("category", "Allgemein")
        allowed_categories = ("Allgemein", "Dashboard", "Ticketsystem", "Verifizierung", "Module")
        if rating not in ("like", "dislike"):
            abort(400, "Please choose 👍 or 👎.")
        if category not in allowed_categories:
            category = "Allgemein"
        # Intentionally do not store account IDs, IP addresses, user agents, or session data.
        entries.append({"rating": rating, "category": category, "comment": request.form.get("comment", "").strip()[:500], "date": datetime.now(timezone.utc).date().isoformat()})
        temp = feedback_file.with_suffix(".tmp")
        temp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, feedback_file)
        return redirect(url_for("anonymous_feedback", sent="1"))
    total = len(entries)
    likes = sum(1 for x in entries if x.get("rating") == "like")
    dislikes = sum(1 for x in entries if x.get("rating") == "dislike")
    cats = ("Allgemein", "Dashboard", "Ticketsystem", "Verifizierung", "Module")
    rows = ''.join('<div class="row"><strong>' + html.escape(cat) + '</strong><span>👍 ' + str(sum(1 for x in entries if x.get("category") == cat and x.get("rating") == "like")) + ' · 👎 ' + str(sum(1 for x in entries if x.get("category") == cat and x.get("rating") == "dislike")) + '</span></div>' for cat in cats)
    notice = '<div class="notice">Thank you! Your feedback has been saved anonymously.</div>' if request.args.get("sent") == "1" else ""
    body = '<section class="card"><span class="pill">ANONYMOUS FEEDBACK</span><h1>How do you like IronWolf?</h1><p>Es werden keine Discord-ID, kein Name und keine IP-Adresse im Feedback-Datensatz gespeichert. Die Statistik ist zusammengefasst.</p>' + notice + '<form method="post">' + _csrf_field() + '<label>Bereich</label><select name="category"><option>Allgemein</option><option>Dashboard</option><option>Ticketsystem</option><option>Verifizierung</option><option>Module</option></select><label>Bewertung</label><p><label><input type="radio" name="rating" value="like" required> 👍 Gefällt mir</label><label><input type="radio" name="rating" value="dislike" required> 👎 Verbesserungsbedarf</label></p><label>Kommentar (optional; bitte keine persönlichen Daten eintragen)</label><textarea name="comment" maxlength="500" placeholder="Was können wir verbessern?"></textarea><button type="submit">Anonym absenden</button></form></section><section class="card"><h2>Feedback-Statistik</h2><div class="grid"><div class="notice">Alle Bewertungen<h2>' + str(total) + '</h2></div><div class="notice">👍 Gefällt<h2>' + str(likes) + '</h2></div><div class="notice">👎 Verbesserungsbedarf<h2>' + str(dislikes) + '</h2></div></div><h3>Nach Bereich</h3>' + rows + '</section>'
    return _render("Anonymes Feedback", body)


_WEBSITE_VERIFY_STORE = data_path("website_verify_links.json")
_WEBSITE_VERIFY_LOCK = threading.Lock()
_WEBSITE_VERIFY_TTL_SECONDS = 600


def _website_verify_redirect_uri():
    configured = _env("WEBSITE_VERIFY_REDIRECT_URI").strip()
    if configured:
        return configured
    public_url = _env("DASHBOARD_PUBLIC_URL").strip().rstrip("/")
    if public_url.startswith("https://"):
        return public_url + "/verify/website/callback"
    return ""


def _website_verify_oauth_ready():
    callback_uri = _website_verify_redirect_uri()
    parsed = urlparse(callback_uri)
    return bool(
        _env("DISCORD_CLIENT_ID") and _env("DISCORD_CLIENT_SECRET")
        and parsed.scheme == "https" and parsed.hostname
        and not parsed.username and not parsed.password
        and not parsed.query and not parsed.fragment
        and parsed.path == "/verify/website/callback"
    )


def _create_website_verify_url(guild_id, discord_user_id):
    if not _website_verify_oauth_ready():
        raise ValueError("Website Verify ist nicht konfiguriert. Setze DASHBOARD_PUBLIC_URL auf die öffentliche HTTPS-Adresse oder WEBSITE_VERIFY_REDIRECT_URI auf die vollständige Callback-URL. Registriere dieselbe Callback-URL zusätzlich im Discord Developer Portal.")
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _WEBSITE_VERIFY_LOCK:
        try:
            store = json.loads(_WEBSITE_VERIFY_STORE.read_text(encoding="utf-8"))
            if not isinstance(store, dict):
                store = {}
        except (OSError, json.JSONDecodeError):
            store = {}
        store = {
            key: row for key, row in store.items()
            if isinstance(row, dict) and float(row.get("expires_at", 0) or 0) > now
            and row.get("status") == "pending"
        }
        store[token] = {
            "guild_id": str(guild_id), "discord_id": str(discord_user_id),
            "created_at": now, "expires_at": now + _WEBSITE_VERIFY_TTL_SECONDS,
            "status": "pending",
        }
        temp = _WEBSITE_VERIFY_STORE.with_suffix(".tmp")
        temp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, _WEBSITE_VERIFY_STORE)
    return request_host_origin() + "/verify/website/start?" + urlencode({"token": token})


def request_host_origin():
    configured = _env("DASHBOARD_PUBLIC_URL").rstrip("/")
    if configured.startswith("https://"):
        return configured
    parsed = urlparse(_website_verify_redirect_uri())
    return "https://" + parsed.netloc


def _website_verify_claim(token):
    now = time.time()
    with _WEBSITE_VERIFY_LOCK:
        try:
            store = json.loads(_WEBSITE_VERIFY_STORE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        row = store.get(token) if isinstance(store, dict) else None
        if not isinstance(row, dict) or row.get("status") != "pending" or float(row.get("expires_at", 0) or 0) <= now:
            return None
        row["status"] = "processing"
        store[token] = row
        temp = _WEBSITE_VERIFY_STORE.with_suffix(".tmp")
        temp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, _WEBSITE_VERIFY_STORE)
        return dict(row)


def _website_verify_finish(token, status):
    with _WEBSITE_VERIFY_LOCK:
        try:
            store = json.loads(_WEBSITE_VERIFY_STORE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        row = store.get(token) if isinstance(store, dict) else None
        if isinstance(row, dict):
            row["status"] = status
            store[token] = row
            temp = _WEBSITE_VERIFY_STORE.with_suffix(".tmp")
            temp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp, _WEBSITE_VERIFY_STORE)


@app.route("/verify/website/start")
def website_verify_start():
    token = request.args.get("token", "")
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{30,100}", token):
        abort(400, "Invalid verification link.")
    with _WEBSITE_VERIFY_LOCK:
        try:
            store = json.loads(_WEBSITE_VERIFY_STORE.read_text(encoding="utf-8"))
            row = store.get(token) if isinstance(store, dict) else None
        except (OSError, json.JSONDecodeError):
            row = None
    if not isinstance(row, dict) or row.get("status") != "pending" or float(row.get("expires_at", 0) or 0) <= time.time():
        return _render("Link expired", '<section class="card"><h1>Link expired or already used</h1><p>Return to Discord and click Website Verify again.</p></section>', 410)
    if not _website_verify_oauth_ready():
        abort(503)
    state = secrets.token_urlsafe(32)
    session["website_verify_state"] = state
    session["website_verify_token"] = token
    query = urlencode({
        "client_id": _env("DISCORD_CLIENT_ID"),
        "redirect_uri": _website_verify_redirect_uri(),
        "response_type": "code", "scope": "identify", "state": state,
    })
    return redirect("https://discord.com/oauth2/authorize?" + query)


@app.route("/verify/website/callback")
def website_verify_callback():
    token = session.pop("website_verify_token", "")
    expected = session.pop("website_verify_state", "")
    state = request.args.get("state", "")
    code = request.args.get("code", "")
    if not token or not code or not state or not expected or not hmac.compare_digest(state, expected):
        return _render("Verification failed", '<section class="card"><h1>Discord sign-in failed</h1><p>Return to Discord and start again.</p></section>', 400)
    pending = _website_verify_claim(token)
    if not pending:
        return _render("Link expired", '<section class="card"><h1>Link expired or already used</h1><p>Return to Discord and click Website Verify again.</p></section>', 410)
    try:
        response = requests.post(
            DISCORD_API + "/oauth2/token",
            data={
                "client_id": _env("DISCORD_CLIENT_ID"),
                "client_secret": _env("DISCORD_CLIENT_SECRET"),
                "grant_type": "authorization_code", "code": code,
                "redirect_uri": _website_verify_redirect_uri(),
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10,
        )
        response.raise_for_status()
        access_token = response.json()["access_token"]
        profile = requests.get(DISCORD_API + "/users/@me",
            headers={"Authorization": "Bearer " + access_token}, timeout=10)
        profile.raise_for_status()
        discord_user_id = str(profile.json().get("id", ""))
        if not discord_user_id or discord_user_id != str(pending.get("discord_id")):
            _website_verify_finish(token, "rejected")
            return _render("Wrong Discord account", '<section class="card"><h1>Wrong Discord account</h1><p>Sign in with the same Discord account that clicked the verification button.</p></section>', 403)
        if not _bot or not _guild_config:
            raise RuntimeError("Discord bot is unavailable")
        guild = _bot.get_guild(int(pending["guild_id"]))
        if guild is None:
            raise RuntimeError("The Discord server is unavailable")
        member = guild.get_member(int(discord_user_id))
        if member is None:
            member = asyncio.run_coroutine_threadsafe(
                guild.fetch_member(int(discord_user_id)), _bot.loop
            ).result(timeout=15)
        cfg = _guild_config(int(pending["guild_id"]))
        role_id = cfg.get("verified_role")
        role = guild.get_role(int(role_id)) if role_id else None
        if role is None or guild.me is None or role.is_default() or role >= guild.me.top_role or not guild.me.guild_permissions.manage_roles:
            raise RuntimeError("The configured verification role cannot be assigned")
        async def grant_role_and_dm():
            unverified_id = cfg.get("unverified_role")
            unverified = guild.get_role(int(unverified_id)) if unverified_id else None
            if unverified and unverified in member.roles:
                await member.remove_roles(unverified, reason="Website Verify completed")
            role_granted = await _bot.assign_limited_verification_role(
                member, role, reason="Website Verify completed"
            )
            await _bot.refresh_verification_panel(guild, cfg)

            dashboard_url = _env("DASHBOARD_PUBLIC_URL").strip().rstrip("/") or request_host_origin()
            client_id = _env("DISCORD_CLIENT_ID").strip()
            bot_invite_url = (
                "https://discord.com/oauth2/authorize?" + urlencode({
                    "client_id": client_id,
                    "scope": "bot applications.commands",
                    "permissions": "0",
                })
            ) if client_id else ""
            server_invite_url = str(getattr(guild, "vanity_url", "") or "")
            if not server_invite_url:
                invite_channel = guild.system_channel
                if invite_channel is None or not invite_channel.permissions_for(guild.me).create_instant_invite:
                    invite_channel = next((
                        channel for channel in guild.text_channels
                        if channel.permissions_for(guild.me).create_instant_invite
                    ), None)
                if invite_channel is not None:
                    try:
                        invite = await invite_channel.create_invite(
                            max_age=0, max_uses=0, unique=False,
                            reason="Website Verify success message: server invite",
                        )
                        server_invite_url = invite.url
                    except (discord.Forbidden, discord.HTTPException):
                        print(f"[WEBSITE VERIFY] Could not create server invite for guild {guild.id}.", flush=True)

            link_view = discord.ui.View(timeout=None)
            link_view.add_item(discord.ui.Button(
                label="Dashboard", style=discord.ButtonStyle.link, url=dashboard_url, emoji="🌐"
            ))
            if server_invite_url:
                link_view.add_item(discord.ui.Button(
                    label="Discord-Server", style=discord.ButtonStyle.link, url=server_invite_url, emoji="💬"
                ))
            if bot_invite_url:
                link_view.add_item(discord.ui.Button(
                    label="Bot einladen", style=discord.ButtonStyle.link, url=bot_invite_url, emoji="🤖"
                ))
            try:
                status_message = (
                    "✅ Du wurdest erfolgreich auf **" + guild.name + "** verifiziert!\n"
                    "Nutze die Buttons unten für das Dashboard, den Discord-Server und den Bot-Einladungslink."
                )
                if not role_granted:
                    status_message += (
                        "\n\nℹ️ Die begrenzte Verifizierungsrolle ist bereits an die ersten 30 Mitglieder vergeben."
                    )
                await member.send(status_message, view=link_view)
            except (discord.Forbidden, discord.HTTPException):
                print(f"[WEBSITE VERIFY] Could not DM user {discord_user_id}; role was assigned.", flush=True)
            return dashboard_url, server_invite_url, bot_invite_url

        future = asyncio.run_coroutine_threadsafe(grant_role_and_dm(), _bot.loop)
        dashboard_url, server_invite_url, bot_invite_url = future.result(timeout=25)
        _website_verify_finish(token, "completed")
        link_rows = (
            '<p>🌐 <a href="' + html.escape(dashboard_url, quote=True) + '">IronWolf Dashboard</a></p>'
            + ('<p>💬 <a href="' + html.escape(server_invite_url, quote=True) + '">Discord-Server beitreten</a></p>' if server_invite_url else '')
            + ('<p>🤖 <a href="' + html.escape(bot_invite_url, quote=True) + '">IronWolf Bot einladen</a></p>' if bot_invite_url else '')
        )
        return _render("Verified", '<section class="card"><h1>✅ You are verified!</h1><p>Your Discord account has been verified successfully.</p>' + link_rows + '<p>You can return to Discord now.</p></section>')
    except Exception as exc:
        _website_verify_finish(token, "failed")
        print(f"[WEBSITE VERIFY] Completion failed: {type(exc).__name__}: {exc}", flush=True)
        return _render("Verification failed", '<section class="card"><h1>Verification could not be completed</h1><p>Check that IronWolf is online and has Manage Roles permission, then try again from Discord.</p></section>', 502)


@app.route("/login")
def login():
    if not _oauth_ready():
        return _render("OAuth-Einrichtung", '<div class="card"><h1>Discord OAuth2 fehlt</h1><p>Bitte konfiguriere <code>DISCORD_CLIENT_ID</code>, <code>DISCORD_CLIENT_SECRET</code>, <code>DASHBOARD_REDIRECT_URI</code> und <code>DASHBOARD_SECRET_KEY</code> in Railway. Der Redirect muss exakt auf <code>/callback</code> zeigen.</p></div>', 503)
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    next_path = request.args.get("next", "")
    session["oauth_next"] = next_path if next_path.startswith("/") and not next_path.startswith("//") else ""
    query = urlencode({
        "client_id": _env("DISCORD_CLIENT_ID"),
        "redirect_uri": _env("DASHBOARD_REDIRECT_URI"),
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
        "prompt": "consent",
    })
    return redirect("https://discord.com/oauth2/authorize?" + query)


@app.route("/callback")
def callback():
    code = request.args.get("code", "")
    state = request.args.get("state", "")
    expected = session.pop("oauth_state", "")
    if not code or not state or not expected or not hmac.compare_digest(state, expected):
        return _render("Anmeldung fehlgeschlagen", '<div class="card"><h1>OAuth-Prüfung fehlgeschlagen</h1><p>Bitte versuche die Anmeldung erneut.</p><a class="button" href="/login">Erneut anmelden</a></div>', 400)
    if not _oauth_ready():
        abort(503)
    try:
        response = requests.post(
            DISCORD_API + "/oauth2/token",
            data={
                "client_id": _env("DISCORD_CLIENT_ID"),
                "client_secret": _env("DISCORD_CLIENT_SECRET"),
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _env("DASHBOARD_REDIRECT_URI"),
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        response.raise_for_status()
        token_data = response.json()
        token = token_data["access_token"]
        profile = requests.get(DISCORD_API + "/users/@me", headers={"Authorization": "Bearer " + token}, timeout=10)
        profile.raise_for_status()
    except (requests.RequestException, ValueError, KeyError):
        return _render("Anmeldung fehlgeschlagen", '<div class="card"><h1>Discord konnte nicht erreicht werden</h1><p>Bitte versuche es später erneut.</p></div>', 502)
    next_path = session.pop("oauth_next", "")
    session.clear()
    session.permanent = True
    session["access_token"] = token
    if token_data.get("refresh_token"):
        session["refresh_token"] = token_data["refresh_token"]
    session["access_token_expires_at"] = time.time() + int(token_data.get("expires_in", 604800))
    profile_data = profile.json()
    session["user_id"] = str(profile_data.get("id", ""))
    session["discord_username"] = str(profile_data.get("global_name") or profile_data.get("username") or "Discord user")[:100]
    session["csrf_token"] = secrets.token_urlsafe(32)
    return redirect(next_path if next_path.startswith("/") and not next_path.startswith("//") else url_for("index"))


@app.route("/logout", methods=["POST"])
def logout():
    if not _csrf_ok():
        abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
    session.clear()
    return redirect(url_for("index"))


@app.route("/premium", methods=["GET", "POST"])
def premium_page():
    login = _require_login()
    if login:
        return login
    actor_id = str(session.get("user_id", ""))
    if actor_id != PREMIUM_ADMIN_ID:
        abort(404)

    notice = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        if _bot is None or _config is None:
            abort(503, "Der Bot ist momentan nicht verfügbar.")
        guild_id = request.form.get("guild_id", "").strip()
        action = request.form.get("action", "").strip().lower()
        if not guild_id.isdigit() or action not in {"enable", "disable"}:
            abort(400, "Ungültige Server-ID oder Aktion.")
        guild = _bot.get_guild(int(guild_id))
        if guild is None:
            abort(404, "Der Server ist nicht mit IronWolf verbunden.")
        guild_cfg = _config.setdefault(str(guild.id), {})
        if action == "enable":
            guild_cfg["premium_server_override"] = "premium"
            guild_cfg["premium_server_granted_by"] = actor_id
            guild_cfg["premium_server_granted_at"] = datetime.now(timezone.utc).isoformat()
            message = "Premium für " + guild.name + " aktiviert."
        else:
            guild_cfg.pop("premium_server_override", None)
            guild_cfg.pop("premium_server_granted_by", None)
            guild_cfg.pop("premium_server_granted_at", None)
            message = "Manuelles Premium für " + guild.name + " deaktiviert."
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Server Premium", actor_id, action)
        return redirect(url_for("premium_page", updated="1", message=message))

    updated_message = request.args.get("message", "")
    if request.args.get("updated") == "1" and updated_message:
        notice = '<div class="notice">✅ ' + html.escape(updated_message[:180]) + '</div>'
    guild_rows = []
    if _bot:
        for guild in sorted(_bot.guilds, key=lambda item: item.name.casefold()):
            cfg = _config.setdefault(str(guild.id), {}) if _config is not None else {}
            enabled = cfg.get("premium_server_override") in {"premium", "premium_plus"}
            effective_premium = guild_plan(cfg) == "premium"
            trial_active = guild_trial_active(cfg)
            christmas_premium_active = False
            if cfg.get("ironwolf_december_2026_premium"):
                try:
                    christmas_expiry = datetime.fromisoformat(str(cfg.get("ironwolf_december_2026_premium_expires_at") or "").replace("Z", "+00:00"))
                    if christmas_expiry.tzinfo is None:
                        christmas_expiry = christmas_expiry.replace(tzinfo=timezone.utc)
                    christmas_premium_active = christmas_expiry > datetime.now(timezone.utc)
                except (TypeError, ValueError):
                    christmas_premium_active = False
            if enabled:
                status = '<span style="color:#62e6b4;font-weight:800">● PREMIUM AKTIV · MANUELL</span>'
            elif christmas_premium_active and effective_premium:
                status = '<span style="color:#f6c76b;font-weight:800">🎄 WEIHNACHTS-PREMIUM AKTIV</span>'
            elif effective_premium and trial_active:
                status = '<span style="color:#7dd3fc;font-weight:800">● PREMIUM AKTIV · TESTPHASE</span>'
            elif effective_premium:
                status = '<span style="color:#f6c76b;font-weight:800">● FREE PREMIUM AKTIV</span>'
            else:
                status = '<span class="muted">● FREE</span>'
            action = "disable" if enabled else "enable"
            button = "Premium deaktivieren" if enabled else "Premium aktivieren"
            guild_rows.append(
                '<tr data-search="' + html.escape((guild.name + " " + str(guild.id)).casefold(), quote=True) + '">'
                '<td><strong>' + html.escape(guild.name) + '</strong></td>'
                '<td><code>' + str(guild.id) + '</code></td>'
                '<td>' + status + '</td><td>'
                '<form method="post">' + _csrf_field()
                + '<input type="hidden" name="guild_id" value="' + str(guild.id) + '">'
                + '<input type="hidden" name="action" value="' + action + '">'
                + '<button class="' + ("secondary" if enabled else "") + '" type="submit">'
                + button + '</button></form></td></tr>'
            )
    body = (
        '<section class="iw-hero"><span class="iw-kicker">IRONWOLF · ADMIN CENTER</span>'
        '<h1>🛡️ Server-Premium verwalten</h1>'
        '<p>Hier siehst du den tatsächlichen Premium-Status jedes Servers – einschließlich kostenlosem Aktions-Premium, Großserver-Premium und Testphasen. '
        'Manuelles Premium kannst du weiterhin pro Server aktivieren oder deaktivieren.</p>'
        '</section>' + notice
        + '<section class="card"><h2>Discord-Server auswählen</h2>'
        '<input id="premium-server-search" type="search" placeholder="Servername oder Discord-ID suchen" '
        'aria-label="Server suchen" style="width:100%;margin:8px 0 14px">'
        + ('<div style="overflow-x:auto"><table><thead><tr><th>Servername</th><th>Discord-ID</th><th>Status</th><th>Aktion</th></tr></thead><tbody id="premium-server-list">'
           + ''.join(guild_rows) + '</tbody></table></div>' if guild_rows else
           '<p class="muted">Der Bot ist aktuell mit keinem Discord-Server verbunden.</p>')
        + '</section><p><a class="button secondary" href="/">Zur Serverübersicht</a></p>'
        + '<script>(function(){const i=document.getElementById("premium-server-search");const rows=[...document.querySelectorAll("#premium-server-list tr")];if(!i)return;i.addEventListener("input",()=>{const q=i.value.trim().toLowerCase();rows.forEach(r=>{r.hidden=!r.dataset.search.includes(q);});});})();</script>'
    )
    return _render("Server-Premium · IronWolf", body)


@app.route("/premium/users", methods=["GET", "POST"])
def premium_users_admin():
    login = _require_login()
    if login:
        return login
    if str(session.get("user_id", "")) != PREMIUM_ADMIN_ID:
        abort(404)
    return redirect(url_for("premium_page"))


@app.route("/guild/<guild_id>/premium", methods=["GET", "POST"])
def guild_premium(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    user_id = str(session.get("user_id", ""))
    actor = guild.get_member(int(user_id)) if user_id.isdigit() else None
    # Always derive the displayed plan from the same entitlement check used by
    # feature gates, including temporary free-Premium campaigns and rewards.
    plan = guild_plan(cfg)
    trial_active = guild_trial_active(cfg)
    trial_used = bool(cfg.get("premium_trial_used"))
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        action = request.form.get("action", "link")
        if action == "start_trial":
            if cfg.get("premium_trial_used"):
                abort(403, "Die kostenlose 15-Tage-Testphase wurde auf diesem Server bereits verwendet.")
            now = datetime.now(timezone.utc)
            cfg["premium_trial_used"] = True
            cfg["premium_trial_started_at"] = now.isoformat()
            cfg["premium_trial_expires_at"] = (now + timedelta(days=15)).isoformat()
            _save_json(data_path("config.json"), _config)
            return redirect(url_for("guild_premium", guild_id=gid))
        abort(403, "Premium kann nur zentral im Website-Admin-Menü einem Discord-Server zugewiesen werden.")

    free_premium_expiry = (
        cfg.get("ironwolf_december_2026_premium_expires_at")
        if cfg.get("ironwolf_december_2026_premium")
        else cfg.get("ironwolf_large_server_premium_expires_at")
    )
    free_premium_active = plan == "premium" and not trial_active and cfg.get("premium_server_override") not in {"premium", "premium_plus"}
    if not free_premium_active:
        free_premium_expiry = None

    labels = {"free": "Free", "premium": "Premium", "premium_plus": "Premium"}
    rows = []
    for feature, label in PREMIUM_FEATURES.items():
        if feature == "branding":
            continue
        entitled = guild_has_feature(cfg, feature)
        if trial_active:
            status = "Enabled · 15-Tage-Testphase"
        elif entitled and free_premium_active:
            status = "Enabled · kostenloses Premium"
        else:
            status = "Enabled für diesen Server" if entitled else "Nicht im Server-Premium enthalten"
        feature_links = {
            "ticket": ("/guild/" + gid + "/tickets", "Ticket-System verwalten"),
            "branding": ("/guild/" + gid + "/tickets", "Ticket-Branding einstellen"),
            "custom_bot": ("/guild/" + gid + "/custom-bot", "Customize server bot profile"),
            "security": ("/guild/" + gid + "/commands", "Security-Befehle verwalten"),
            "automation": ("/guild/" + gid + "/automation", "Automation einstellen"),
            "invite_tracker": ("/guild/" + gid + "?section=general", "Invite Tracker einstellen"),
        }
        link_url, link_label = feature_links.get(feature, ("/guild/" + gid, "Serververwaltung öffnen"))
        rows.append('<div class="card"><h2>' + html.escape(label) + '</h2><p>' + html.escape(status) + '</p><p><a class="button" href="' + html.escape(link_url) + '">' + html.escape(link_label) + ' →</a></p></div>')

    if trial_active:
        plan_display = "Premium-Testphase"
        expiry_display = str(cfg.get("premium_trial_expires_at", ""))[:10]
    elif free_premium_active and cfg.get("ironwolf_december_2026_premium"):
        plan_display = "🎄 Weihnachts-Premium · aktiv"
        expiry_display = str(free_premium_expiry or "")[:10]
    elif free_premium_active:
        plan_display = "Free Premium · aktiv"
        expiry_display = str(free_premium_expiry or "")[:10]
    else:
        plan_display = labels.get(plan, "Free")
        expiry_display = ""

    body = (
        '<section class="card hero"><span class="pill">SERVER PREMIUM</span><h1 style="margin-top:14px">Premium für ' + html.escape(guild.name) + '</h1>'
        '<p>Premium wird direkt diesem Discord-Server zugewiesen. Benutzerkonten schalten keine Serverfunktionen mehr frei.</p>'
        '<div class="notice">Aktueller Plan: <strong>' + html.escape(plan_display) + '</strong></div>'
    )
    if trial_active:
        body += '<p>Premium ist auf diesem Server bis einschließlich <strong>' + html.escape(expiry_display) + '</strong> aktiv. Danach endet die Testphase automatisch.</p>'
    elif free_premium_active:
        body += '<p>🎁 Dieser Server hat aktuell kostenloses Premium. Alle Premium-Module sind während des Aktionszeitraums freigeschaltet.'
        if expiry_display:
            body += ' Das kostenlose Premium läuft bis einschließlich <strong>' + html.escape(expiry_display) + '</strong>.'
        body += '</p>'
    elif plan == "premium":
        body += '<p>Dieser Server hat Premium. Alle Premium-Module sind verfügbar.</p>'
    elif not trial_used:
        body += '<p>Alle Premium-Module sind gesperrt, bis der Server zentral freigeschaltet wird oder du die kostenlose Testphase startest.</p>'
        body += '<form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="start_trial"><button type="submit">🎁 15 Tage Premium kostenlos starten</button></form>'
    else:
        body += '<p>Die kostenlose Testphase wurde bereits verwendet und ist abgelaufen. Alle Premium-Module sind gesperrt. Wende dich an den Support für Premium.</p>'
    body += '</section><div class="grid">' + "".join(rows) + '</div><p><a class="button secondary" href="/guild/' + gid + '">Zur Serververwaltung</a></p>'
    return _render(guild.name + " · Premium", body)


@app.route("/guild/<guild_id>/automation", methods=["GET", "POST"])
def guild_automation(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    user_id = str(session.get("user_id", ""))
    actor = guild.get_member(int(user_id)) if user_id.isdigit() else None
    job = cfg.setdefault("automation_announcement", {"enabled": False, "channel_id": None, "message": "", "interval_minutes": 1440, "next_run_at": None})
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        if not guild_has_feature(cfg, "automation"):
            abort(403, "Automation Pro ist nur mit einem verknüpften Premium-Konto verfügbar.")
        action = request.form.get("automation_action", "save")
        templates = cfg.setdefault("automation_templates", [])
        if not isinstance(templates, list):
            templates = []
            cfg["automation_templates"] = templates
        if action in {"delete_template", "duplicate_template", "use_template"}:
            template_id = request.form.get("template_id", "")
            template = next((item for item in templates if isinstance(item, dict) and str(item.get("id")) == template_id), None)
            if template is None:
                abort(404, "Vorlage nicht gefunden.")
            if action == "delete_template":
                templates.remove(template)
            elif action == "duplicate_template":
                clone = dict(template)
                clone["id"] = secrets.token_hex(4)
                clone["title"] = (str(clone.get("title", "Vorlage")) + " (Kopie)")[:80]
                templates.append(clone)
                templates[:] = templates[-25:]
            else:
                job.update({"enabled": False, "channel_id": template.get("channel_id"), "message": template.get("message", ""), "interval_minutes": int(template.get("interval_minutes", 1440) or 1440), "next_run_at": None})
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Nachrichtenplaner", session.get("user_id"), "Änderung gespeichert")
            return redirect(url_for("guild_automation", guild_id=gid))
        channel_raw = request.form.get("channel_id", "").strip()
        message = request.form.get("message", "").strip()
        enabled = request.form.get("enabled") == "on"
        try:
            channel_id = int(channel_raw)
            interval = int(request.form.get("interval_minutes", "1440"))
        except (TypeError, ValueError):
            abort(400, "Bitte einen gültigen Kanal und ein gültiges Intervall auswählen.")
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            abort(400, "Bitte einen gültigen Textkanal dieses Servers auswählen.")
        if not message or len(message) > 1800:
            abort(400, "Die Nachricht muss zwischen 1 und 1800 Zeichen lang sein.")
        if interval < 60 or interval > 10080:
            abort(400, "Das Intervall muss zwischen 60 Minuten und 7 Tagen liegen.")
        if action == "save_template":
            templates.append({"id": secrets.token_hex(4), "title": request.form.get("template_title", "").strip()[:80] or "Nachrichtenvorlage", "channel_id": channel.id, "message": message, "interval_minutes": interval})
            templates[:] = templates[-25:]
        else:
            job.update({"enabled": enabled, "channel_id": channel.id, "message": message, "interval_minutes": interval})
            job["next_run_at"] = (datetime.now(timezone.utc) + timedelta(minutes=interval)).isoformat() if enabled else None
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Nachrichtenplaner", session.get("user_id"), "Änderung gespeichert")
        return redirect(url_for("guild_automation", guild_id=gid))
    if not guild_has_feature(cfg, "automation"):
        body = '<section class="card"><h1>⚙️ Automation Pro</h1><p>Geplante Nachrichten sind eine Premium-Funktion. Verknüpfe zuerst dein berechtigtes Konto auf der Premium-Seite.</p><a class="button" href="/guild/' + gid + '/premium">Manage Premium →</a></section>'
    else:
        channel_options = '<option value="">— Textkanal auswählen —</option>'
        for channel in guild.text_channels:
            selected = " selected" if str(job.get("channel_id") or "") == str(channel.id) else ""
            channel_options += '<option value="' + str(channel.id) + '"' + selected + '>' + html.escape(channel.name) + '</option>'
        checked = " checked" if job.get("enabled") else ""
        last_run = html.escape(str(job.get("last_run_at", "Noch kein Lauf")).replace("T", " ")[:19])
        next_run = html.escape(str(job.get("next_run_at", "Nicht geplant")).replace("T", " ")[:19])
        run_status = str(job.get("last_status", "pending"))
        status_label = {"success": "Letzter Lauf erfolgreich", "error": "Letzter Lauf mit Fehler", "pending": "Noch kein Lauf protokolliert"}.get(run_status, "Status unbekannt")
        status_color = "#3fbf91" if run_status == "success" else ("#e6a23c" if run_status == "error" else "#8ca0b3")
        last_error = html.escape(str(job.get("last_error", ""))[:300])
        run_summary = (
            '<div class="notice"><strong>Automationsstatus</strong><p>Letzter Lauf: ' + last_run
            + '<br>Nächster Lauf: ' + next_run + '<br><span style="color:' + status_color + '">' + status_label + '</span>'
            + (('<br>Fehler: ' + last_error) if last_error else '')
            + '</p></div>'
        )
        body = (
            '<section class="card hero"><span class="pill">PREMIUM+</span><h1 style="margin-top:14px">⚙️ Automation Pro</h1>'
            '<p>Veröffentliche automatisch wiederkehrende Server-Ankündigungen. Die erste Nachricht wird erst nach dem gewählten Intervall gesendet.</p>'
            + run_summary +
            '<div class="notice">Mindestens 60 Minuten zwischen Nachrichten; maximale Nachrichtenlänge 1800 Zeichen. Erwähnungen werden standardmäßig deaktiviert.</div>'
            '<form method="post">' + _csrf_field() +
            '<label for="channel_id">Zielkanal</label><select id="channel_id" name="channel_id" required>' + channel_options + '</select>'
            '<label for="message">Nachricht</label><textarea id="message" name="message" maxlength="1800" required>' + html.escape(str(job.get("message", ""))) + '</textarea>'
            '<label for="interval_minutes">Intervall in Minuten (60–10080)</label><input id="interval_minutes" name="interval_minutes" type="number" min="60" max="10080" step="1" value="' + str(max(60, min(10080, int(job.get("interval_minutes", 1440) or 1440)))) + '" required>'
            '<div class="check"><input type="checkbox" id="enabled" name="enabled"' + checked + '><label for="enabled">Automation aktivieren</label></div>'
            '<label for="template_title">Vorlagenname (optional)</label><input id="template_title" name="template_title" maxlength="80" placeholder="z. B. Wöchentliche Ankündigung">'
            '<button type="submit" name="automation_action" value="save">Automation speichern</button> <button class="secondary" type="submit" name="automation_action" value="save_template">Als Vorlage speichern</button></form></section>'
        )
        templates = cfg.get("automation_templates", [])
        if isinstance(templates, list) and templates:
            body += '<section class="card"><h2>📚 Gespeicherte Nachrichtenvorlagen</h2><p class="muted">Vorlagen können in die Automation geladen oder dupliziert werden. Beim Laden bleibt die Automation zunächst deaktiviert.</p>'
            for template in templates:
                if not isinstance(template, dict):
                    continue
                tid = html.escape(str(template.get("id", "")), quote=True)
                body += '<div class="row"><div><strong>' + html.escape(str(template.get("title", "Vorlage"))) + '</strong><p class="muted">' + html.escape(str(template.get("message", ""))[:100]) + '</p></div><div class="grid">'
                for action_name, action_label in (("use_template", "Vorlage laden"), ("duplicate_template", "Duplizieren"), ("delete_template", "Löschen")):
                    body += '<form method="post">' + _csrf_field() + '<input type="hidden" name="automation_action" value="' + action_name + '"><input type="hidden" name="template_id" value="' + tid + '"><button class="secondary" type="submit">' + action_label + '</button></form>'
                body += '</div></div>'
            body += '</section>'
    body += '<p><a class="button secondary" href="/guild/' + gid + '">Zur Serververwaltung</a></p>'
    return _render(guild.name + " · Automation Pro", body)



@app.route("/guild/<guild_id>/mitgliedsausweis", methods=["GET", "POST"])
def guild_ausweis(guild_id):
    """Configure the member ID application and card."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _config.setdefault(gid, {})
    defaults = {
        "id_card_enabled": False, "id_card_title": "🪪 Mitgliedsausweis",
        "id_card_description": "Beantrage hier deinen digitalen Mitgliedsausweis für {server}.",
        "id_card_color": "5865F2", "id_card_show_id": True, "id_card_show_joined": True,
        "id_card_show_created": False, "id_card_show_roles": True, "id_card_role_id": None,
        "id_card_auto_approve": False, "id_card_review_channel_id": None, "id_card_review_role_id": None, "id_card_output_channel_id": None,
        "id_card_questions": ["Wie lautet dein gewünschter Ausweisname?", "Warum benötigst du einen Ausweis?"],
    }
    for key, value in defaults.items():
        cfg.setdefault(key, value.copy() if isinstance(value, list) else value)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        color = request.form.get("color", "5865F2").strip().lstrip("#")
        if not title or len(title) > 256 or len(description) > 3500:
            abort(400, "Titel oder Description sind zu lang oder leer.")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", color):
            abort(400, "Bitte eine gültige Ausweisfarbe auswählen.")
        questions = [line.strip() for line in request.form.get("questions", "").splitlines() if line.strip()]
        if len(questions) > 5:
            abort(400, "Es sind maximal 5 Ausweisfragen erlaubt.")
        if any(len(question) > 45 for question in questions):
            abort(400, "Jede Frage darf höchstens 45 Zeichen lang sein.")
        if not questions:
            questions = defaults["id_card_questions"]
        role_value = request.form.get("id_card_role_id", "").strip()
        review_role_value = request.form.get("id_card_review_role_id", "").strip()
        channel_value = request.form.get("id_card_review_channel_id", "").strip()
        output_channel_value = request.form.get("id_card_output_channel_id", "").strip()
        valid_roles = {str(role.id) for role in guild.roles if not role.is_default() and not role.managed}
        valid_channels = {str(channel.id) for channel in guild.text_channels}
        if role_value and role_value not in valid_roles:
            abort(400, "Ungültige Ausweisrolle.")
        if review_role_value and review_role_value not in valid_roles:
            abort(400, "Ungültige Teamrolle.")
        if channel_value and channel_value not in valid_channels:
            abort(400, "Ungültiger Prüfkanal.")
        if output_channel_value and output_channel_value not in valid_channels:
            abort(400, "Ungültiger Ausweis-Ausgabekanal.")
        auto = request.form.get("id_card_auto_approve") == "on"
        if not auto and (not channel_value or not review_role_value):
            abort(400, "Für manuelle Prüfung bitte einen Prüfkanal und eine Teamrolle auswählen oder automatische Ausstellung aktivieren.")
        cfg.update({
            "id_card_enabled": request.form.get("id_card_enabled") == "on",
            "id_card_title": title, "id_card_description": description, "id_card_color": color.upper(),
            "id_card_role_id": int(role_value) if role_value else None,
            "id_card_auto_approve": auto,
            "id_card_review_channel_id": int(channel_value) if channel_value else None,
            "id_card_review_role_id": int(review_role_value) if review_role_value else None,
            "id_card_output_channel_id": int(output_channel_value) if output_channel_value else None,
            "id_card_questions": questions,
        })
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Ausweissystem", session.get("user_id"),
            ("aktiviert" if cfg["id_card_enabled"] else "deaktiviert") + f"; Fragen: {len(questions)}; Modus: {'automatisch' if auto else 'Teamprüfung'}")
        return redirect(url_for("guild_ausweis", guild_id=gid, saved="1"))
    roles = [(role.id, role.name) for role in sorted(guild.roles, key=lambda item: item.position, reverse=True) if not role.is_default() and not role.managed]
    role_options = '<option value="">Keine Rolle vergeben</option>' + ''.join('<option value="' + str(rid) + '"' + (' selected' if str(cfg.get("id_card_role_id") or "") == str(rid) else '') + '>' + html.escape(name) + '</option>' for rid, name in roles)
    review_role_options = '<option value="">Teamrolle auswählen</option>' + ''.join('<option value="' + str(rid) + '"' + (' selected' if str(cfg.get("id_card_review_role_id") or "") == str(rid) else '') + '>' + html.escape(name) + '</option>' for rid, name in roles)
    channel_options = '<option value="">Prüfkanal auswählen</option>' + ''.join('<option value="' + str(ch.id) + '"' + (' selected' if str(cfg.get("id_card_review_channel_id") or "") == str(ch.id) else '') + '>' + html.escape(ch.name) + '</option>' for ch in guild.text_channels)
    output_channel_options = '<option value="">Kein zusätzlicher Kanal</option>' + ''.join('<option value="' + str(ch.id) + '"' + (' selected' if str(cfg.get("id_card_output_channel_id") or "") == str(ch.id) else '') + '>' + html.escape(ch.name) + '</option>' for ch in guild.text_channels)
    def checked(key):
        return " checked" if cfg.get(key, defaults.get(key, False)) else ""
    success = '<div class="notice">✅ Ausweis-Einstellungen gespeichert.</div>' if request.args.get("saved") == "1" else ""
    body = (
        '<section class="card"><span class="pill">IRONWOLF · ID CENTER</span><h1>🪪 Ausweissystem</h1>'
        '<p class="muted">/ausweis veröffentlicht das Antrags-Panel. Mitglieder klicken auf „Ausweis beantragen“ und beantworten bis zu 10 Fragen privat per DM. Die Antworten werden auf einem gemeinsamen Ausweisbild zusammengefasst. Standardmäßig ist das System aus.</p>' + success +
        '<form method="post">' + _csrf_field() +
        '<div class="check"><input type="checkbox" id="id_card_enabled" name="id_card_enabled"' + checked("id_card_enabled") + '><label for="id_card_enabled">Ausweissystem aktivieren</label></div>'
        '<label for="title">Ausweis-Titel</label><input id="title" name="title" maxlength="256" required value="' + html.escape(str(cfg.get("id_card_title", defaults["id_card_title"])), quote=True) + '">'
        '<label for="description">Panel-Description</label><textarea id="description" name="description" maxlength="3500">' + html.escape(str(cfg.get("id_card_description", defaults["id_card_description"]))) + '</textarea>'
        '<label for="color">Ausweisfarbe</label><input id="color" name="color" type="color" value="#' + html.escape(str(cfg.get("id_card_color", "5865F2")).lstrip("#"), quote=True) + '">'
        '<h3>Ausstellung</h3><div class="check"><input type="checkbox" id="id_card_auto_approve" name="id_card_auto_approve"' + checked("id_card_auto_approve") + '><label for="id_card_auto_approve">Anträge automatisch genehmigen und Ausweis direkt erstellen</label></div>'
        '<label for="id_card_review_role_id">Teamrolle für manuelle Prüfung</label><select id="id_card_review_role_id" name="id_card_review_role_id">' + review_role_options + '</select>'
        '<label for="id_card_review_channel_id">Kanal für Ausweisanträge / Teamprüfung</label><select id="id_card_review_channel_id" name="id_card_review_channel_id">' + channel_options + '</select>'
        '<label for="id_card_output_channel_id">Optionaler Kanal für fertige Ausweise</label><select id="id_card_output_channel_id" name="id_card_output_channel_id">' + output_channel_options + '</select>'
        '<small class="muted">Der Ausgabekanal ist optional und erhält den fertigen Ausweis inklusive Antworten. Bei manueller Prüfung müssen Teamrolle und Prüfkanal gesetzt sein. Admins und Server-Verwalter können ebenfalls prüfen.</small>'
        '<label for="id_card_role_id">Optionale Ausweisrolle nach Genehmigung</label><select id="id_card_role_id" name="id_card_role_id">' + role_options + '</select>'
        '<h3>Formularfragen (maximal 5)</h3><label for="questions">Eine Frage pro Zeile, maximal 45 Zeichen je Frage</label><textarea id="questions" name="questions" rows="5" maxlength="250">' + html.escape("\n".join(cfg.get("id_card_questions", defaults["id_card_questions"])[:5])) + '</textarea>'
        '<p class="muted">Auf dem Ausweis erscheinen ausschließlich die Überschriften und Antworten deiner eigenen Formularfragen. Du bestimmst selbst, welche Angaben abgefragt und angezeigt werden.</p>'
        '<button type="submit">💾 Ausweissystem speichern</button></form>'
        '<p class="notice">Der Ausweis ist ein digitaler Server-Ausweis, kein amtlicher Identitätsnachweis. Der Bot benötigt passende Rollen- und Kanalrechte.</p>'
        + '<p><a class="button secondary" href="/guild/' + gid + '">← Serverübersicht</a></p></section>'
    )
    return _render(guild.name + " · Ausweissystem", body)

@app.route("/guild/<guild_id>/birthdays", methods=["GET", "POST"])
def birthday_dashboard(guild_id):
    """Birthday settings, registration panel publishing and saved birthday overview."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    birthdays = cfg.setdefault("birthdays", {})
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        action = request.form.get("action", "save")
        if action == "delete_birthday":
            user_id = request.form.get("user_id", "").strip()
            if user_id in birthdays:
                birthdays.pop(user_id, None)
                cfg.setdefault("birthday_greeted_year", {}).pop(user_id, None)
                _save_json(data_path("config.json"), _config)
                if _bot and getattr(_bot, "loop", None) and _bot.loop.is_running() and hasattr(_bot, "refresh_birthday_calendar"):
                    try:
                        asyncio.run_coroutine_threadsafe(_bot.refresh_birthday_calendar(guild, cfg), _bot.loop).result(timeout=15)
                    except Exception as exc:
                        print(f"[DASHBOARD] Birthday calendar refresh after delete failed: {type(exc).__name__}: {exc}", flush=True)
                _audit_dashboard_change(guild.id, "Geburtstage", session.get("user_id"), "Geburtstag entfernt: " + user_id)
            return redirect(url_for("birthday_dashboard", guild_id=gid))
        channel_raw = request.form.get("birthday_channel", "").strip()
        signup_channel_raw = request.form.get("birthday_signup_channel", "").strip()
        role_raw = request.form.get("birthday_role_id", "").strip()
        valid_channels = {str(channel.id) for channel in guild.text_channels}
        valid_roles = {str(role.id) for role in guild.roles}
        if channel_raw and channel_raw not in valid_channels:
            abort(400, "Bitte einen gültigen Textkanal für Geburtstagsgrüße auswählen.")
        if signup_channel_raw and signup_channel_raw not in valid_channels:
            abort(400, "Bitte einen gültigen Textkanal für den Eintragen-Button auswählen.")
        if role_raw and role_raw not in valid_roles:
            abort(400, "Bitte eine gültige Geburtstagsrolle auswählen.")
        cfg["birthday_channel"] = int(channel_raw) if channel_raw else None
        cfg["birthday_signup_channel"] = int(signup_channel_raw) if signup_channel_raw else None
        cfg["birthday_role_id"] = int(role_raw) if role_raw else None
        cfg["birthday_message"] = request.form.get("birthday_message", "").strip()[:1000]
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Geburtstage", session.get("user_id"), "Geburtstags-Einstellungen gespeichert")
        # Saving settings also publishes/refreshes the signup panel when a signup channel is selected.
        if signup_channel_raw:
            if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
                abort(503, "Der Bot ist gerade nicht bereit. Einstellungen wurden gespeichert; der Button konnte noch nicht gesendet werden.")
            panel_channel = guild.get_channel(int(signup_channel_raw))
            if not isinstance(panel_channel, discord.TextChannel):
                abort(400, "Der ausgewählte Kanal ist kein Textkanal.")
            embed = discord.Embed(
                title="🎂 Geburtstag eintragen",
                description="Trage deinen Geburtstag über den Button ein. Es werden nur Tag und Monat gespeichert. An deinem Geburtstag erhältst du eine Glückwunschnachricht und – falls eingerichtet – die Geburtstagsrolle.",
                color=discord.Color.from_rgb(83, 160, 255),
            )
            embed.set_footer(text="IronWolf · Geburtstag eintragen")
            async def _send_birthday_panel():
                panel_message = await panel_channel.send(embed=embed, view=_bot.BirthdayRegisterView(), allowed_mentions=discord.AllowedMentions.none())
                cfg["birthday_signup_message_id"] = panel_message.id
                calendar_message = await panel_channel.send(
                    embed=discord.Embed(title="🎂 Geburtstagskalender", description="Die Liste wird automatisch aktualisiert, sobald Mitglieder ihren Geburtstag eintragen.", color=discord.Color.from_rgb(83, 160, 255)),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                cfg["birthday_calendar_message_id"] = calendar_message.id
                if hasattr(_bot, "refresh_birthday_calendar"):
                    await _bot.refresh_birthday_calendar(guild, cfg)
                _save_json(data_path("config.json"), _config)
                return panel_message
            try:
                asyncio.run_coroutine_threadsafe(_send_birthday_panel(), _bot.loop).result(timeout=20)
            except Exception as exc:
                print(f"[DASHBOARD] Birthday panel send failed in guild {gid}: {type(exc).__name__}: {exc}", flush=True)
                abort(502, "Einstellungen wurden gespeichert, aber der Geburtstags-Button konnte nicht gesendet werden. Prüfe Bot-Rechte und Railway-Logs.")
            _audit_dashboard_change(guild.id, "Geburtstage", session.get("user_id"), "Geburtstags-Einstellungen gespeichert und Eintragen-Button gesendet")
        return redirect(url_for("birthday_dashboard", guild_id=gid))
    selected_channel = str(cfg.get("birthday_channel") or "")
    selected_signup_channel = str(cfg.get("birthday_signup_channel") or "")
    selected_role = str(cfg.get("birthday_role_id") or "")
    channel_options = ['<option value="">— Kein Geburtstagskanal —</option>']
    signup_channel_options = ['<option value="">— Kanal auswählen —</option>']
    for channel in guild.text_channels:
        selected = " selected" if str(channel.id) == selected_channel else ""
        channel_options.append(f'<option value="{channel.id}"{selected}>{html.escape(channel.name)}</option>')
        signup_selected = " selected" if str(channel.id) == selected_signup_channel else ""
        signup_channel_options.append(f'<option value="{channel.id}"{signup_selected}>{html.escape(channel.name)}</option>')
    role_options = ['<option value="">— Keine Geburtstagsrolle —</option>']
    bot_member = guild.get_member(_bot.user.id) if _bot and _bot.user else None
    can_manage_roles = bool(bot_member and bot_member.guild_permissions.manage_roles)
    for role in reversed(guild.roles):
        if role.is_default() or role.managed:
            continue
        selected = " selected" if str(role.id) == selected_role else ""
        can_assign = bool(can_manage_roles and bot_member and role < bot_member.top_role)
        # Allow admins to select the intended role even before fixing bot permissions
        # or hierarchy. Show a warning instead of disabling every role in the dropdown.
        suffix = "" if can_assign else " (Bot-Rechte/Rollenposition prüfen)"
        role_options.append(f'<option value="{role.id}"{selected}>{html.escape(role.name + suffix)}</option>')
    month_names = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]
    month_entries = [[] for _ in range(12)]
    for user_id, birthday in birthdays.items():
        if not isinstance(birthday, dict):
            continue
        try:
            month = int(birthday.get("month", 0))
            day = int(birthday.get("day", 0))
            if not 1 <= month <= 12 or not 1 <= day <= 31:
                continue
            member = guild.get_member(int(user_id))
            display_name = member.display_name if member else "Unbekanntes Mitglied"
            month_entries[month - 1].append((day, display_name, str(user_id)))
        except (TypeError, ValueError):
            continue
    month_cards = []
    for month_index, month_name in enumerate(month_names):
        entries = sorted(month_entries[month_index], key=lambda entry: (entry[0], entry[1].casefold()))
        if entries:
            items = ''.join('<li><strong>' + f'{day:02d}.' + '</strong> ' + html.escape(name) + '<form method="post" style="display:inline;margin-left:8px">' + _csrf_field() + '<input type="hidden" name="action" value="delete_birthday"><input type="hidden" name="user_id" value="' + html.escape(user_id) + '"><button class="secondary" style="margin:0;padding:3px 8px;font-size:12px" type="submit">Entfernen</button></form></li>' for day, name, user_id in entries)
        else:
            items = '<li class="muted">Noch keine Geburtstage</li>'
        month_cards.append('<section class="card" style="margin:0"><h2>' + month_name + '</h2><ul style="margin:0;padding-left:22px">' + items + '</ul></section>')
    rows = []
    for month_index, entries in enumerate(month_entries):
        for day, display_name, user_id in entries:
            rows.append('<tr><td>' + html.escape(display_name) + '</td><td>' + f'{day:02d}.{month_index + 1:02d}.' + '</td><td><form method="post" style="margin:0">' + _csrf_field() + '<input type="hidden" name="action" value="delete_birthday"><input type="hidden" name="user_id" value="' + html.escape(user_id) + '"><button class="secondary" type="submit">Entfernen</button></form></td></tr>')
    if not rows:
        rows.append('<tr><td colspan="3" class="muted">Noch keine Geburtstage gespeichert. Mitglieder können den Button unten verwenden oder /geburtstag nutzen.</td></tr>')
    body = '<section class="card hero"><span class="pill">🎂 COMMUNITY-MODUL</span><h1>Geburtstagskalender</h1><p>Stelle einen Eintragen-Button bereit, verwalte Geburtstagsgrüße und optional eine Tagesrolle.</p><p>Es wird nur Tag und Monat gespeichert – kein Geburtsjahr.</p></section>'
    body += '<section class="card"><h2>⚙️ Geburtstags-Einstellungen</h2><form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="save"><label for="birthday_channel">Kanal für automatische Geburtstagsgrüße</label><select id="birthday_channel" name="birthday_channel">' + ''.join(channel_options) + '</select><label for="birthday_signup_channel">Kanal für den Geburtstag-eintragen-Button</label><select id="birthday_signup_channel" name="birthday_signup_channel">' + ''.join(signup_channel_options) + '</select><label for="birthday_role_id">Optionale Geburtstagsrolle (wird am Geburtstag vergeben und danach entfernt)</label><select id="birthday_role_id" name="birthday_role_id">' + ''.join(role_options) + '</select><label for="birthday_message">Nachricht</label><small>Platzhalter: {mention}, {user}, {server}</small><textarea id="birthday_message" name="birthday_message" maxlength="1000">' + html.escape(str(cfg.get("birthday_message") or "🎂 Alles Gute zum Geburtstag, {mention}! Wir wünschen dir einen tollen Tag! 🎉")) + '</textarea><button type="submit">Einstellungen speichern</button></form><p class="muted">Der Bot braucht im Zielkanal die Berechtigung, Nachrichten und Embeds zu senden. Für die Rolle muss seine höchste Rolle über der Geburtstagsrolle liegen und „Rollen verwalten“ erlaubt sein.</p></section>'
    body += '<section class="card"><h2>🗓️ Geburtstage nach Monat (' + str(len(birthdays)) + ')</h2><p class="muted">Sobald ein Mitglied seinen Geburtstag einträgt, erscheint sein Name automatisch unter dem passenden Monat.</p><div class="grid">' + ''.join(month_cards) + '</div></section>'
    body += '<section class="card"><h2>🧭 Schnellzugriff</h2><a class="button secondary" href="/guild/' + gid + '/commands">Befehle & Slash-Commands ansehen →</a> <a class="button secondary" href="/guild/' + gid + '">Zur Serverübersicht →</a></section>'
    return _render("Geburtstagskalender", body)



@app.route("/guild/<guild_id>/auto-nickname", methods=["GET", "POST"])
def auto_nickname_dashboard(guild_id):
    """Configure multiple role-triggered Discord nickname rules."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    roles = [r for r in guild.roles if not r.is_default() and not r.managed]
    limit = 50

    rules = cfg.get("auto_nickname_rules")
    if not isinstance(rules, list):
        old_role = cfg.get("auto_nickname_role_id")
        old_value = str(cfg.get("auto_nickname_value") or "").strip()
        rules = ([{"role_id": int(old_role), "nickname": old_value}]
                 if old_role and old_value else [])
    rules = [item for item in rules if isinstance(item, dict)]

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Reload the page.")
        actor_id = str(session.get("user_id", ""))
        actor = guild.get_member(int(actor_id)) if actor_id.isdigit() else None
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild or actor.guild_permissions.manage_roles):
            abort(403, "Administrator, Manage Server, or Manage Roles permission is required.")
        action = request.form.get("action", "save").strip().lower()
        if action == "delete_rule":
            try:
                rule_index = int(request.form.get("rule_index", ""))
            except (TypeError, ValueError):
                abort(400, "Invalid AutoNickname rule.")
            if rule_index < 0 or rule_index >= len(rules):
                abort(400, "AutoNickname rule not found.")
            deleted_rule = rules.pop(rule_index)
            cfg["auto_nickname_rules"] = rules
            cfg["auto_nickname_role_id"] = rules[0]["role_id"] if rules else None
            cfg["auto_nickname_value"] = rules[0]["nickname"] if rules else ""
            _save_json(data_path("config.json"), _config)

            async def _sync_deleted_nickname_rule():
                import bot as bot_module
                live_guild = _bot.get_guild(guild.id) if _bot else None
                if live_guild is None:
                    raise RuntimeError("The bot is not connected to this Discord server.")
                role_id = int(deleted_rule["role_id"])
                members = [member async for member in live_guild.fetch_members(limit=None)]
                restored = 0
                for member in members:
                    if any(role.id == role_id for role in member.roles):
                        if await bot_module.apply_auto_nickname(
                            member,
                            "AutoNickname: configured rule deleted; recalculate nickname",
                        ):
                            restored += 1
                return restored

            try:
                if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
                    raise RuntimeError("The bot is not online.")
                asyncio.run_coroutine_threadsafe(_sync_deleted_nickname_rule(), _bot.loop).result(timeout=90)
            except Exception as exc:
                print(f"[DASHBOARD] AutoNickname delete sync failed for guild {guild.id}: {type(exc).__name__}: {exc}", flush=True)
                _audit_dashboard_change(guild.id, "AutoNickname", actor_id, "Rule deleted; nickname sync pending")
                return redirect(url_for("auto_nickname_dashboard", guild_id=str(guild.id), deleted="1", sync_error="1"))
            _audit_dashboard_change(guild.id, "AutoNickname", actor_id, f"Rule for role {deleted_rule.get('role_id')} deleted and affected nicknames recalculated")
            return redirect(url_for("auto_nickname_dashboard", guild_id=str(guild.id), deleted="1"))

        if action != "save":
            abort(400, "Unknown AutoNickname action.")
        role_ids = request.form.getlist("role_id")
        nicknames = request.form.getlist("nickname")
        submitted = []
        seen_roles = set()
        for role_id, nickname in zip(role_ids, nicknames):
            role_id = role_id.strip()
            nickname = nickname.strip()
            if not role_id and not nickname:
                continue
            if not role_id or not nickname:
                abort(400, "Each AutoNickname rule needs both a role and a nickname prefix.")
            if role_id not in {str(r.id) for r in roles}:
                abort(400, "Select a valid role.")
            if role_id in seen_roles:
                abort(400, "Each role can only be used once in AutoNickname.")
            if len(nickname) > 32:
                abort(400, "Nickname prefix must be 32 characters or fewer.")
            seen_roles.add(role_id)
            submitted.append({"role_id": int(role_id), "nickname": nickname})
        if len(submitted) > limit:
            abort(403, f"The AutoNickname limit is {limit} rules.")
        cfg["auto_nickname_rules"] = submitted
        # Keep legacy keys in sync for older bot versions during rolling deploys.
        cfg["auto_nickname_role_id"] = submitted[0]["role_id"] if submitted else None
        cfg["auto_nickname_value"] = submitted[0]["nickname"] if submitted else ""
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "AutoNickname", actor_id, "AutoNickname rules updated")
        return redirect(url_for("auto_nickname_dashboard", guild_id=str(guild.id), saved="1"))

    body = '<section class="card"><span class="pill">AUTO NICKNAME</span><h1>AutoNickname</h1><p>Configure a nickname prefix for each role. The member’s Discord display name is added after the prefix.</p>'
    if request.args.get("saved"):
        body += '<div class="notice">AutoNickname rules saved.</div>'
    if request.args.get("deleted"):
        body += '<div class="notice">AutoNickname rule deleted. Nicknames for members with that role were recalculated and restored where appropriate.</div>'
    if request.args.get("sync_error"):
        body += '<div class="notice">Rule deleted, but nickname synchronization could not finish. Check that the bot is online and has Manage Nicknames permission.</div>'
    remaining_rules = max(0, limit - len(rules))
    body += '<p><strong>' + str(len(rules)) + ' / ' + str(limit) + ' rules used</strong> · ' + str(remaining_rules) + ' more available · Free</p>'
    body += '<form method="post"><div style="display:flex;flex-direction:column;gap:12px;width:100%;">' + _csrf_field()
    role_list = sorted(roles, key=lambda item: item.position, reverse=True)
    # Show all saved rules plus only the next available empty rule.
    visible_rule_count = min(limit, len(rules) + 1)
    for index in range(visible_rule_count):
        item = rules[index] if index < len(rules) else {}
        selected_role = str(item.get("role_id") or "")
        nickname = str(item.get("nickname") or "")
        body += '<div class="card" style="display:block;width:100%;box-sizing:border-box;position:relative;"><div style="display:flex;align-items:center;justify-content:space-between;gap:12px;"><h3>Rule ' + str(index + 1) + '</h3>'
        if index < len(rules):
            body += '<button type="submit" name="action" value="delete_rule" formaction="" formmethod="post" onclick="this.form.rule_index.value=\'' + str(index) + '\'" style="width:auto;padding:6px 11px;background:#b42318;color:white;border:0;border-radius:8px" aria-label="Delete this AutoNickname rule" title="Delete rule">✕</button>'
        body += '</div><label>Trigger role</label><select name="role_id"><option value="">— Select role —</option>'
        for role in role_list:
            chosen = " selected" if str(role.id) == selected_role else ""
            body += '<option value="' + str(role.id) + '"' + chosen + '>' + html.escape(role.name) + '</option>'
        body += '</select><label>Nickname prefix</label><input type="text" name="nickname" maxlength="32" value="' + html.escape(nickname, quote=True) + '" placeholder="Text before the original username"></div>'
    body += '<input type="hidden" name="rule_index" value="">'
    body += '<small>When a member receives a configured role, the nickname becomes “prefix + Discord display name”. Discord nicknames are limited to 32 characters. Use ✕ to remove a saved rule and recalculate nicknames for members with that role.</small>'
    body += '</div><button type="submit">Save AutoNickname Rules</button></form>'
    body += '<p class="muted">IronWolf needs Manage Nicknames permission and its highest role must be above the member whose nickname it changes.</p>'
    body += '<p><a href="/guild/' + str(guild.id) + '">← Back to server overview</a></p></section>'
    return _render("AutoNickname · IronWolf", body)




@app.route("/guild/<guild_id>/property-sales", methods=["GET", "POST"])
def property_sales_dashboard(guild_id):
    """Configure up to 50 property listings, upload photos and publish Discord embeds."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    settings = cfg.setdefault("property_sales", {})
    items = settings.setdefault("items", [])
    channels = sorted(guild.text_channels, key=lambda c: c.position)
    categories = sorted(guild.categories, key=lambda c: c.position)
    roles = sorted([r for r in guild.roles if not r.is_default() and not r.managed], key=lambda r: r.position, reverse=True)

    def opts(rows, chosen, empty_label):
        out = [f'<option value="">{html.escape(empty_label)}</option>']
        for obj in rows:
            selected = " selected" if str(obj.id) == str(chosen or "") else ""
            label = ("#" if isinstance(obj, discord.TextChannel) else "") + obj.name
            out.append(f'<option value="{obj.id}"{selected}>{html.escape(label)}</option>')
        return "".join(out)

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Reload the page.")
        actor_id = str(session.get("user_id", ""))
        actor = guild.get_member(int(actor_id)) if actor_id.isdigit() else None
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Administrator or Manage Server permission is required.")
        listing_channel = request.form.get("listing_channel_id", "")
        sold_channel = request.form.get("sold_channel_id", "")
        ticket_category = request.form.get("ticket_category_id", "")
        staff_role = request.form.get("staff_role_id", "")
        if listing_channel not in {str(c.id) for c in channels} or sold_channel not in {str(c.id) for c in channels}:
            abort(400, "Please select valid listing and sold channels.")
        if ticket_category not in {str(c.id) for c in categories} or staff_role not in {str(r.id) for r in roles}:
            abort(400, "Please select a valid ticket category and staff role.")
        new_items = []
        upload_dir = data_path("property_images")
        upload_dir.mkdir(parents=True, exist_ok=True)
        import uuid
        from werkzeug.utils import secure_filename
        try:
            property_count = int(request.form.get("property_count", "0"))
        except ValueError:
            abort(400, "Ungültige Anzahl an Anwesen.")
        if property_count < 0 or property_count > 50:
            abort(400, "Es sind maximal 50 Anwesen erlaubt.")
        for idx in range(property_count):
            name = request.form.get(f"property_name_{idx}", "").strip()[:100]
            price_raw = request.form.get(f"property_price_{idx}", "").strip()
            old_id = request.form.get(f"property_id_{idx}", "").strip()
            old = next((x for x in items if x.get("id") == old_id), {}) if old_id else {}
            upload = request.files.get(f"property_image_{idx}")
            image_path = old.get("image_path")
            if upload and upload.filename:
                filename = secure_filename(upload.filename)
                ext = Path(filename).suffix.lower()
                if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
                    abort(400, f"Image {idx + 1}: use PNG, JPG or WEBP.")
                raw = upload.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    abort(400, f"Image {idx + 1}: maximum file size is 8 MB.")
                if not raw:
                    abort(400, f"Image {idx + 1}: uploaded image is empty.")
                image_path = str(upload_dir / f"{uuid.uuid4().hex}{ext}")
                Path(image_path).write_bytes(raw)
            if not name and not price_raw and not upload:
                continue
            try:
                price = int(price_raw.replace(".", "").replace(",", ""))
                if price <= 0:
                    raise ValueError
            except ValueError:
                abort(400, f"Enter a valid positive whole-Euro price for property {idx + 1}.")
            if not name:
                abort(400, f"Enter a name for property {idx + 1}.")
            item = dict(old)
            item.update({"id": old_id or uuid.uuid4().hex[:12], "name": name, "price": price, "paid": min(int(old.get("paid", 0)), price), "image_path": image_path})
            new_items.append(item)
        if len(new_items) > 50:
            abort(400, "A maximum of 50 properties is allowed.")
        settings.update({
            "listing_channel_id": int(listing_channel), "sold_channel_id": int(sold_channel),
            "ticket_category_id": int(ticket_category), "staff_role_id": int(staff_role),
            "items": new_items,
        })
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Property Sales", actor_id, f"Saved {len(new_items)} property listings")
        if request.form.get("publish") == "1":
            if not _bot or not _bot.loop.is_running():
                abort(503, "IronWolf is offline.")
            async def publish_properties():
                cog = _bot.get_cog("PropertySales")
                if cog is None:
                    await _bot.load_extension("property_sales")
                    cog = _bot.get_cog("PropertySales")
                return await cog.publish(guild)
            try:
                asyncio.run_coroutine_threadsafe(publish_properties(), _bot.loop).result(timeout=60)
            except Exception as exc:
                abort(400, "Could not publish property listings: " + str(exc)[:300])
            return redirect(url_for("property_sales_dashboard", guild_id=str(guild.id), published="1"))
        return redirect(url_for("property_sales_dashboard", guild_id=str(guild.id), saved="1"))

    body = '<section class="card"><h1>🏡 Anwesenverkauf</h1>'
    if request.args.get("saved"): body += '<p class="success">Einstellungen gespeichert.</p>'
    if request.args.get("published"): body += '<p class="success">Anwesen-Angebote veröffentlicht bzw. aktualisiert.</p>'
    body += '<p class="muted">Bis zu 50 Anwesen mit Preis und Bild. Vorhandene Angebote werden beim erneuten Veröffentlichen aktualisiert.</p><form method="post" enctype="multipart/form-data">' + _csrf_field()
    body += '<label>Angebotskanal</label><select name="listing_channel_id" required>' + opts(channels, settings.get("listing_channel_id"), "Kanal wählen") + '</select>'
    body += '<label>Verkaufte Anwesen – Kanal</label><select name="sold_channel_id" required>' + opts(channels, settings.get("sold_channel_id"), "Kanal wählen") + '</select>'
    body += '<label>Ticket-Kategorie</label><select name="ticket_category_id" required>' + opts(categories, settings.get("ticket_category_id"), "Kategorie wählen") + '</select>'
    body += '<label>Staff-Rolle zum Pingen und Verwalten</label><select name="staff_role_id" required>' + opts(roles, settings.get("staff_role_id"), "Staff-Rolle wählen") + '</select>'
    body += '<div class="property-heading"><div><h2>🏡 Deine Anwesen-Angebote</h2><p class="muted">Füge nur die Anwesen hinzu, die du wirklich anbieten möchtest. Maximal 50.</p></div><span id="property-count" class="property-count"></span></div>'
    body += '<style>.property-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-top:22px}.property-count{color:var(--muted,#9ca3af);font-size:13px}.property-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px;margin:14px 0}.property-item{border:1px solid var(--border,rgba(148,163,184,.25));border-radius:14px;padding:16px;background:var(--card,#111827);min-width:0}.property-item h3{margin:0 0 12px}.property-item label{display:block;margin:10px 0 5px}.property-item input{width:100%;box-sizing:border-box}.property-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.property-add{border:1px dashed var(--accent,#8b5cf6);background:transparent;color:inherit;border-radius:12px;padding:12px 16px;font-weight:700;cursor:pointer}.property-remove{background:transparent;border:1px solid #dc6666;color:#dc8888;border-radius:9px;padding:7px 10px;cursor:pointer}.property-empty{padding:24px;border:1px dashed var(--border,rgba(148,163,184,.3));border-radius:12px;text-align:center;color:var(--muted,#9ca3af)}</style>'
    body += '<input type="hidden" id="property-count-input" name="property_count" value="' + str(len(items)) + '"><div id="property-list" class="property-list">'
    for idx, item in enumerate(items):
        body += f'<div class="property-item" data-property><h3>🏡 Anwesen <span class="property-number">{idx+1}</span></h3>'
        body += f'<input type="hidden" data-field="property_id" name="property_id_{idx}" value="{html.escape(str(item.get("id", "")), quote=True)}">'
        body += f'<label>Name</label><input data-field="property_name" name="property_name_{idx}" maxlength="100" required value="{html.escape(str(item.get("name", "")), quote=True)}" placeholder="Villa am See">'
        body += f'<label>Kaufpreis in €</label><input data-field="property_price" name="property_price_{idx}" inputmode="numeric" required value="{html.escape(str(item.get("price", "")), quote=True)}" placeholder="500">'
        body += f'<label>Bild (PNG/JPG/WEBP, max. 8 MB)</label><input type="file" data-field="property_image" name="property_image_{idx}" accept=".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp">'
        if item.get("image_path") and Path(item["image_path"]).is_file():
            body += '<p class="muted">✓ Bild gespeichert – bleibt erhalten, wenn du kein neues auswählst.</p>'
        body += '<div class="property-actions"><button type="button" class="property-remove" onclick="removeProperty(this)">✕ Anwesen entfernen</button></div></div>'
    body += '</div><div id="property-empty" class="property-empty"' + (' style="display:none"' if items else '') + '>Noch keine Anwesen angelegt. Klicke auf „＋ Anwesen hinzufügen“, um dein erstes Angebot zu erstellen.</div>'
    body += '<button type="button" class="property-add" id="add-property">＋ Anwesen hinzufügen</button>'
    body += '<template id="property-template"><div class="property-item" data-property><h3>🏡 Anwesen <span class="property-number"></span></h3><input type="hidden" data-field="property_id" value=""><label>Name</label><input data-field="property_name" maxlength="100" required placeholder="Villa am See"><label>Kaufpreis in €</label><input data-field="property_price" inputmode="numeric" required placeholder="500"><label>Bild (PNG/JPG/WEBP, max. 8 MB)</label><input data-field="property_image" type="file" accept=".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp"><div class="property-actions"><button type="button" class="property-remove" onclick="removeProperty(this)">✕ Anwesen entfernen</button></div></div></template>'
    body += '<script>(function(){const list=document.getElementById("property-list"),count=document.getElementById("property-count-input"),badge=document.getElementById("property-count"),empty=document.getElementById("property-empty"),tpl=document.getElementById("property-template");function renumber(){const cards=[...list.querySelectorAll("[data-property]")];cards.forEach((card,i)=>{card.querySelector(".property-number").textContent=i+1;for(const field of card.querySelectorAll("[data-field]")){const key=field.dataset.field;field.name=key+"_"+i;}});count.value=cards.length;badge.textContent=cards.length+" / 50 Anwesen";empty.style.display=cards.length?"none":"block";document.getElementById("add-property").disabled=cards.length>=50;}window.removeProperty=function(btn){btn.closest("[data-property]").remove();renumber();};document.getElementById("add-property").addEventListener("click",()=>{if(list.querySelectorAll("[data-property]").length>=50)return;list.appendChild(tpl.content.cloneNode(true));renumber();});renumber();})();</script>'
    body += '<div class="property-actions"><button type="submit">💾 Einstellungen speichern</button> <button type="submit" name="publish" value="1">🚀 Speichern & Angebote veröffentlichen / aktualisieren</button></div></form>'
    body += '<p class="muted">Kauf-Tickets werden privat für Käufer und Staff erstellt. Staff kann Zahlungen eintragen; erst bei vollständiger Zahlung kann ein Anwesen als verkauft markiert werden.</p></section>'
    return _render("Anwesenverkauf · IronWolf", body)


@app.route("/guild/<guild_id>/absence-management", methods=["GET", "POST"])
def absence_management_dashboard(guild_id):
    """Configure the public absence panel, logging, and role behavior."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    settings = cfg.setdefault("absence_system", {})
    channels = sorted(guild.text_channels, key=lambda channel: channel.position)
    roles = sorted(
        [role for role in guild.roles if not role.is_default() and not role.managed],
        key=lambda role: role.position,
        reverse=True,
    )

    def channel_options(chosen):
        output = ['<option value="">— Select channel —</option>']
        for channel in channels:
            selected = " selected" if str(channel.id) == str(chosen or "") else ""
            output.append('<option value="' + str(channel.id) + '"' + selected + '>#' + html.escape(channel.name) + '</option>')
        return "".join(output)

    def role_options(chosen, allow_none=True):
        output = ['<option value="">— Auto-create Abgemeldet role —</option>' if allow_none else '<option value="">— Select lowest staff role —</option>']
        for role in roles:
            selected = " selected" if str(role.id) == str(chosen or "") else ""
            output.append('<option value="' + str(role.id) + '"' + selected + '>' + html.escape(role.name) + '</option>')
        return "".join(output)

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Reload the page.")
        actor_id = str(session.get("user_id", ""))
        actor = guild.get_member(int(actor_id)) if actor_id.isdigit() else None
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_roles):
            abort(403, "Administrator or Manage Roles permission is required.")
        panel_channel = request.form.get("panel_channel_id", "").strip()
        log_channel = request.form.get("log_channel_id", "").strip()
        role_id = request.form.get("absence_role_id", "").strip()
        staff_role_id = request.form.get("lowest_staff_role_id", "").strip()
        if panel_channel not in {str(channel.id) for channel in channels}:
            abort(400, "Select a valid panel channel.")
        if log_channel not in {str(channel.id) for channel in channels}:
            abort(400, "Select a valid log channel.")
        valid_roles = {str(role.id): role for role in roles}
        if role_id and role_id not in valid_roles:
            abort(400, "Select a valid absence role or leave it empty for automatic creation.")
        if not role_id and staff_role_id not in valid_roles:
            abort(400, "Select the lowest staff role when using automatic role creation.")
        title = request.form.get("panel_title", "").strip()[:256]
        description = request.form.get("panel_description", "").strip()[:4000]
        if not title or not description:
            abort(400, "Enter both an embed title and description.")
        settings.update({
            "panel_channel_id": int(panel_channel),
            "log_channel_id": int(log_channel),
            "absence_role_id": int(role_id) if role_id else None,
            "lowest_staff_role_id": int(staff_role_id),
            "panel_title": title,
            "panel_description": description,
        })
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Absence Management", actor_id, "Absence panel settings updated")
        if request.form.get("publish_panel") == "1":
            if not _bot or not _bot.loop.is_running():
                abort(503, "IronWolf is offline.")
            async def publish():
                cog = _bot.get_cog("AbsenceManagement")
                if cog is None:
                    await _bot.load_extension("absence_system")
                    cog = _bot.get_cog("AbsenceManagement")
                return await cog.publish_panel(guild)
            try:
                asyncio.run_coroutine_threadsafe(publish(), _bot.loop).result(timeout=20)
            except Exception as exc:
                abort(400, "Could not publish the absence panel: " + str(exc)[:300])
            return redirect(url_for("absence_management_dashboard", guild_id=str(guild.id), published="1"))
        return redirect(url_for("absence_management_dashboard", guild_id=str(guild.id), saved="1"))

    body = '<section class="card"><h1>📅 Absence Management</h1>'
    if request.args.get("saved"):
        body += '<p class="success">Settings saved.</p>'
    if request.args.get("published"):
        body += '<p class="success">Absence panel published.</p>'
    body += '<p class="muted">Configure the public sign-out panel, the audit log, and the role assigned during an absence.</p>'
    body += '<form method="post">' + _csrf_field()
    body += '<label>Panel channel</label><select name="panel_channel_id" required>' + channel_options(settings.get("panel_channel_id")) + '</select>'
    body += '<label>Log channel</label><select name="log_channel_id" required>' + channel_options(settings.get("log_channel_id")) + '</select>'
    body += '<label>Absence role (optional)</label><select name="absence_role_id">' + role_options(settings.get("absence_role_id")) + '</select>'
    body += '<label>Lowest staff role</label><select name="lowest_staff_role_id" required>' + role_options(settings.get("lowest_staff_role_id"), False) + '</select>'
    body += '<p class="muted">If no absence role is selected, IronWolf creates “Abgemeldet” and places it directly below the selected lowest staff role. IronWolf needs Manage Roles and its highest role must be above both roles.</p>'
    body += '<label>Embed title</label><input name="panel_title" maxlength="256" required value="' + html.escape(str(settings.get("panel_title") or "Absence Registration"), quote=True) + '">'
    body += '<label>Embed description</label><textarea name="panel_description" maxlength="4000" rows="4" required>' + html.escape(str(settings.get("panel_description") or "Use the button below to report your absence.")) + '</textarea>'
    body += '<button type="submit" style="margin-top:14px">Save settings</button> <button type="submit" name="publish_panel" value="1" style="margin-top:14px">Save & publish panel</button></form>'
    body += '<p class="muted">Members enter a reason, a start date, and a duration of 1–20 days. Their Discord ID is recorded automatically. One day before the end, IronWolf sends a DM with an extension button. On expiry, the absence role is removed and the return is logged.</p>'
    body += '<p><a href="/guild/' + str(guild.id) + '">← Back to server overview</a></p></section>'
    return _render("Absence Management · IronWolf", body)


@app.route("/guild/<guild_id>/auto-role", methods=["GET", "POST"])
def auto_role_dashboard(guild_id):
    """Configure automatic roles for human members and bot accounts on join."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    limit = 10
    roles = sorted(
        [role for role in guild.roles if not role.is_default() and not role.managed],
        key=lambda role: role.position,
        reverse=True,
    )
    valid_ids = {str(role.id) for role in roles}

    member_ids = cfg.get("auto_role_member_ids", [])
    bot_ids = cfg.get("auto_role_bot_ids", [])
    if not isinstance(member_ids, list):
        member_ids = [member_ids] if member_ids else []
    if not isinstance(bot_ids, list):
        bot_ids = [bot_ids] if bot_ids else []
    member_ids = [str(value) for value in member_ids if str(value) in valid_ids]
    bot_ids = [str(value) for value in bot_ids if str(value) in valid_ids]

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Reload the page.")
        actor_id = str(session.get("user_id", ""))
        actor = guild.get_member(int(actor_id)) if actor_id.isdigit() else None
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild or actor.guild_permissions.manage_roles):
            abort(403, "Administrator, Manage Server, or Manage Roles permission is required.")

        submitted = {}
        for form_key, config_key, label in (
            ("member_role_ids", "auto_role_member_ids", "Member"),
            ("bot_role_ids", "auto_role_bot_ids", "Bot"),
        ):
            values = request.form.getlist(form_key)
            cleaned = []
            for value in values:
                value = value.strip()
                if not value:
                    continue
                if value not in valid_ids:
                    abort(400, f"Select a valid role for {label}.")
                if value not in cleaned:
                    cleaned.append(value)
            if len(cleaned) > limit:
                abort(403, f"The AutoRole limit is {limit} role(s) for {label.lower()} accounts.")
            submitted[config_key] = [int(value) for value in cleaned]

        cfg.update(submitted)
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "AutoRole", actor_id, "Automatic join roles updated")
        return redirect(url_for("auto_role_dashboard", guild_id=str(guild.id), saved="1"))

    def role_picker(name, selected, title, description, picker_id):
        markup = (
            '<section class="card" style="margin-top:16px">'
            '<div style="display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap">'
            '<h2 style="margin:0">' + title + '</h2>'
            '<span class="pill" data-role-summary>' + str(len(selected)) + ' / ' + str(limit) + ' selected</span>'
            '</div><p class="muted">' + description + '</p>'
            '<div data-role-picker="' + picker_id + '">'
            '<input type="search" data-role-search placeholder="Search roles..." aria-label="Search ' + title + '" autocomplete="off">'
            '<div class="role-picker-tools">'
            '<small data-role-count>' + str(len(roles)) + ' roles available</small>'
            '<button type="button" class="secondary" data-role-clear>Clear selection</button>'
            '</div><div class="role-picker">'
        )
        for role in roles:
            role_id = str(role.id)
            checked = " checked" if role_id in selected else ""
            search_text = html.escape((role.name + " " + role_id).casefold(), quote=True)
            markup += (
                '<label class="role-option" data-search="' + search_text + '">'
                '<input type="checkbox" name="' + name + '" value="' + role_id + '"' + checked + '>'
                '<span>' + html.escape(role.name) + '</span></label>'
            )
        markup += '</div></div></section>'
        return markup

    body = '<section class="card"><span class="pill">AUTOMATION</span><h1>AutoRole</h1>'
    body += '<p>Choose the roles IronWolf should assign automatically when a member or bot joins your server.</p>'
    if request.args.get("saved"):
        body += '<div class="notice">AutoRole settings saved.</div>'
    body += (
        '<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px">'
        '<div class="card"><strong>Member roles</strong><h2>' + str(len(member_ids)) + ' / ' + str(limit) + '</h2><small>Selected</small></div>'
        '<div class="card"><strong>Bot roles</strong><h2>' + str(len(bot_ids)) + ' / ' + str(limit) + '</h2><small>Selected</small></div>'
        '<div class="card"><strong>Free plan</strong><h2>' + str(limit) + '</h2><small>Maximum per group</small></div>'
        '</div>'
    )
    body += '<form method="post">' + _csrf_field()
    body += role_picker("member_role_ids", member_ids, "👤 Roles for human members", "These roles are assigned to regular members when they join.", "member")
    body += role_picker("bot_role_ids", bot_ids, "🤖 Roles for bot accounts", "These roles are assigned only to bot accounts when they join.", "bots")
    body += '<button type="submit" style="margin-top:18px">Save AutoRole Settings</button></form>'
    body += '<p class="muted">Free: up to 10 roles per group. IronWolf needs Manage Roles, and its highest role must be above every selected role.</p>'
    body += '<p><a href="/guild/' + str(guild.id) + '">← Back to server overview</a></p></section>'
    return _render("AutoRole · IronWolf", body)


@app.route("/team-management/<guild_id>", methods=["GET", "POST"])
@app.route("/guild/<guild_id>/team-management", methods=["GET", "POST"])
def team_management_dashboard(guild_id):
    """Dashboard-only team role and rank management."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    roles = {str(r.id): r for r in guild.roles if not r.is_default() and not r.managed}
    channels = {str(c.id): c for c in guild.text_channels}
    ladder_key = "team_rank_role_ids"

    def role_options(chosen):
        result = ['<option value="">— Select role —</option>']
        for role in sorted(roles.values(), key=lambda r: r.position, reverse=True):
            selected = " selected" if str(role.id) == str(chosen) else ""
            result.append('<option value="' + str(role.id) + '"' + selected + '>' + html.escape(role.name) + '</option>')
        return "".join(result)

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Reload the page.")
        actor_id = str(session.get("user_id", ""))
        actor = guild.get_member(int(actor_id)) if actor_id.isdigit() else None
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_roles):
            abort(403, "Administrator or Manage Roles permission is required.")
        action = request.form.get("team_action", "save_settings")

        if action == "save_one_setting":
            setting = request.form.get("setting", "").strip()
            if setting == "team_roles":
                values = request.form.getlist("team_role_ids")
                if any(value not in roles for value in values):
                    abort(400, "Invalid team role.")
                cfg["team_role_ids"] = list(dict.fromkeys(values))
            elif setting in {"high_role", "ban_role"}:
                value = request.form.get("role_id", "").strip()
                if value and value not in roles:
                    abort(400, "Invalid role.")
                cfg["high_team_role_id" if setting == "high_role" else "team_ban_role_id"] = int(value) if value else None
            elif setting in {"channel", "channel_uprank", "channel_downrank", "channel_team_ban", "channel_team_kick"}:
                value = request.form.get("channel_id", "").strip()
                if value and value not in channels:
                    abort(400, "Invalid channel.")
                channel_key = {
                    "channel": "team_management_channel_id",
                    "channel_uprank": "team_uprank_channel_id",
                    "channel_downrank": "team_downrank_channel_id",
                    "channel_team_ban": "team_ban_announcement_channel_id",
                    "channel_team_kick": "team_kick_announcement_channel_id",
                }[setting]
                cfg[channel_key] = int(value) if value else None
            elif setting == "rank_roles":
                ladder = []
                for index in range(1, 9):
                    value = request.form.get("rank_" + str(index), "").strip()
                    if value:
                        if value not in roles or value in ladder:
                            abort(400, "Invalid or duplicate rank role.")
                        ladder.append(value)
                cfg[ladder_key] = ladder
            else:
                abort(400, "Unknown team setting.")
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Team Management Setting", actor_id, setting + " updated")
            return redirect(url_for("team_management_dashboard", guild_id=gid, action="settings", saved="1"))

        if action == "save_settings":
            team_ids = request.form.getlist("team_role_ids")
            if any(value not in roles for value in team_ids):
                abort(400, "Invalid team role.")
            ladder = []
            for index in range(1, 9):
                value = request.form.get("rank_" + str(index), "").strip()
                if value:
                    if value not in roles or value in ladder:
                        abort(400, "Invalid or duplicate rank role.")
                    ladder.append(value)
            high = request.form.get("high_team_role_id", "").strip()
            ban = request.form.get("team_ban_role_id", "").strip()
            channel = request.form.get("team_channel_id", "").strip()
            if (high and high not in roles) or (ban and ban not in roles) or (channel and channel not in channels):
                abort(400, "Invalid role or channel selection.")
            cfg["team_role_ids"] = list(dict.fromkeys(team_ids))
            cfg[ladder_key] = ladder
            cfg["high_team_role_id"] = int(high) if high else None
            cfg["team_ban_role_id"] = int(ban) if ban else None
            cfg["team_management_channel_id"] = int(channel) if channel else None
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Team Management Settings", actor_id, "Team roles and notification channel updated")
            return redirect(url_for("team_management_dashboard", guild_id=gid, saved="1"))

        if action == "publish_panel":
            panel_channel_id = request.form.get("panel_channel_id", "").strip()
            if panel_channel_id not in channels:
                abort(400, "Select a valid channel for the Team Management panel.")
            title = request.form.get("panel_title", "").strip()[:256] or (guild.name + " · Team Management")
            description = request.form.get("panel_description", "").strip()[:4000]
            color_raw = request.form.get("panel_color", "#5865F2").strip()
            if not re.fullmatch(r"#[0-9A-Fa-f]{6}", color_raw):
                abort(400, "Enter a valid hex color.")
            enabled = [key for key in ("uprank", "downrank", "team_kick", "team_ban") if request.form.get("panel_" + key) == "on"]
            if not enabled:
                abort(400, "Enable at least one Team Management button.")
            panel = {"channel_id": int(panel_channel_id), "title": title, "description": description, "color": color_raw, "enabled": enabled}
            cfg["team_management_panel"] = panel
            _save_json(data_path("config.json"), _config)
            if not _bot or not _bot.loop.is_running():
                abort(503, "IronWolf is offline.")
            async def publish_team_panel():
                target = guild.get_channel(int(panel_channel_id))
                if not isinstance(target, discord.TextChannel):
                    raise ValueError("The selected channel is no longer available.")
                perms = target.permissions_for(guild.me)
                if not perms.send_messages or not perms.embed_links:
                    raise ValueError("IronWolf needs Send Messages and Embed Links in the selected channel.")
                embed = discord.Embed(title=title, description=description or "Choose a team action below.", color=int(color_raw[1:], 16))
                embed.set_footer(text="IronWolf · Team Management")
                view = _bot.TeamManagementActionView(guild.id)
                old_id = cfg.get("team_management_panel_message_id")
                old_channel_id = cfg.get("team_management_panel_channel_id")
                message = None
                if str(old_channel_id) == str(panel_channel_id) and str(old_id or "").isdigit():
                    try:
                        message = await target.fetch_message(int(old_id))
                    except discord.NotFound:
                        message = None
                if message:
                    await message.edit(embed=embed, view=view)
                else:
                    message = await target.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
                cfg["team_management_panel_message_id"] = message.id
                cfg["team_management_panel_channel_id"] = target.id
                _save_json(data_path("config.json"), _config)
                return message.id, target.name
            try:
                message_id, channel_name = asyncio.run_coroutine_threadsafe(publish_team_panel(), _bot.loop).result(timeout=30)
                _audit_dashboard_change(guild.id, "Team Management Panel", actor_id, "Panel published/updated in #" + channel_name)
                return redirect(url_for("team_management_dashboard", guild_id=gid, panel_sent="1"))
            except Exception as exc:
                print("[DASHBOARD] Team panel publish failed: " + type(exc).__name__ + ": " + str(exc)[:250], flush=True)
                return _render("Team panel could not be published", '<section class="card"><h1>Team panel could not be published</h1><p>' + html.escape(str(exc)[:300]) + '</p></section>', 500)

        member_raw = request.form.get("member_id", "").strip()
        member_raw = re.sub(r"^<@!?(\d+)>$", r"\1", member_raw)
        reason = request.form.get("reason", "").strip()
        if not member_raw.isdigit():
            abort(400, "Select a valid member.")
        if not reason or len(reason) > 500:
            abort(400, "Enter a reason (maximum 500 characters).")
        announcement_channel_keys = {
            "uprank": "team_uprank_channel_id",
            "downrank": "team_downrank_channel_id",
            "team_ban": "team_ban_announcement_channel_id",
            "team_kick": "team_kick_announcement_channel_id",
        }
        channel_id = request.form.get("announcement_channel_id", "").strip()
        if channel_id not in channels:
            abort(400, "Select an announcement channel for this module.")
        cfg[announcement_channel_keys[action]] = int(channel_id)
        _save_json(data_path("config.json"), _config)
        if action in {"team_ban", "team_kick"} and not cfg.get("team_role_ids") and not cfg.get(ladder_key):
            abort(400, "Configure at least one Team Member Role or Rank Role in Team Settings first.")
        if action not in {"uprank", "downrank", "team_ban", "team_kick"}:
            abort(400, "Unknown team action.")
        old_role_raw = request.form.get("old_role_id", "").strip()
        new_role_raw = request.form.get("new_role_id", "").strip()
        if action in {"uprank", "downrank"}:
            if old_role_raw not in roles or new_role_raw not in roles:
                abort(400, "Select both the old role and the new role.")
            if old_role_raw == new_role_raw:
                abort(400, "The old role and new role must be different.")
        duration = request.form.get("ban_duration", "permanent").strip()
        duration_seconds = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}.get(duration)
        if action == "team_ban" and duration not in {"permanent", "1h", "24h", "7d", "30d"}:
            abort(400, "Select a valid Team Ban duration.")
        if not _bot or not _bot.loop.is_running():
            abort(503, "IronWolf is offline.")

        async def apply_action():
            try:
                member = guild.get_member(int(member_raw)) or await guild.fetch_member(int(member_raw))
            except discord.NotFound:
                raise ValueError("Member not found in this server.")
            bot_member = guild.me
            if bot_member is None or not bot_member.guild_permissions.manage_roles:
                raise ValueError("IronWolf needs Manage Roles permission.")
            team_ids = {int(x) for x in cfg.get("team_role_ids", []) if str(x).isdigit()}
            ladder = [int(x) for x in cfg.get(ladder_key, []) if str(x).isdigit()]
            high = cfg.get("high_team_role_id")
            if str(high or "").isdigit():
                team_ids.add(int(high))
            team_roles = [r for r in member.roles if r.id in team_ids or r.id in ladder]
            if any(r >= bot_member.top_role for r in team_roles):
                raise ValueError("Move IronWolf's highest role above all configured team roles.")
            previous_rank = next((r for r in team_roles if r.id in ladder), None)
            old_role_names = [r.name for r in team_roles]
            if action in {"uprank", "downrank"}:
                previous_rank = guild.get_role(int(old_role_raw))
                target_role = guild.get_role(int(new_role_raw))
                if previous_rank is None or target_role is None:
                    raise ValueError("One of the selected roles no longer exists.")
                if previous_rank not in member.roles:
                    raise ValueError("The selected old role is not assigned to this member.")
                if previous_rank >= bot_member.top_role or target_role >= bot_member.top_role:
                    raise ValueError("Move IronWolf's highest role above both selected roles.")
                if previous_rank.managed or target_role.managed or previous_rank.is_default() or target_role.is_default():
                    raise ValueError("Managed and @everyone roles cannot be changed.")
                await member.remove_roles(previous_rank, reason=reason)
                await member.add_roles(target_role, reason=reason)
                old_name = previous_rank.name
                description = member.mention + " moved from **" + old_name + "** to **" + target_role.name + "**."
                action_title = "Uprank" if action == "uprank" else "Downrank"
            elif action == "team_ban":
                ban_id = cfg.get("team_ban_role_id")
                ban_role = guild.get_role(int(ban_id)) if str(ban_id or "").isdigit() else None
                if ban_role is None:
                    raise ValueError("Configure a Team Ban role first.")
                if ban_role >= bot_member.top_role:
                    raise ValueError("Move IronWolf's highest role above the Team Ban role.")
                if not team_roles:
                    raise ValueError("This member has no configured team roles to suspend.")
                if team_roles:
                    await member.remove_roles(*team_roles, reason=reason)
                await member.add_roles(ban_role, reason=reason)
                if duration_seconds:
                    schedules = cfg.setdefault("team_ban_schedules", [])
                    schedules[:] = [row for row in schedules if not (isinstance(row, dict) and str(row.get("user_id")) == str(member.id))]
                    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=duration_seconds)).isoformat()
                    schedules.append({
                        "user_id": str(member.id),
                        "role_ids": [r.id for r in team_roles],
                        "ban_role_id": ban_role.id,
                        "expires_at": expires_at,
                        "reason": reason[:500],
                    })
                    _save_json(data_path("config.json"), _config)
                    duration_label = {"1h": "1 hour", "24h": "24 hours", "7d": "7 days", "30d": "30 days"}[duration]
                    description = member.mention + " received a **temporary Team Ban** for " + duration_label + ". Previous team roles will be restored automatically."
                else:
                    description = member.mention + " received a **permanent Team Ban**. Team roles were removed."
                action_title = "Team Ban"
            else:
                if team_roles:
                    await member.remove_roles(*team_roles, reason=reason)
                description = member.mention + " was removed from the team. They remain in the Discord server."
                action_title = "TT-Team Kick"

            channel = channels[channel_id]
            embed = discord.Embed(title=guild.name + " Team Management · " + action_title, description=description, color=discord.Color.orange(), timestamp=datetime.now(timezone.utc))
            embed.add_field(name="Moderator", value="<@" + actor_id + ">", inline=True)
            embed.add_field(name="Member", value=member.mention, inline=True)
            embed.add_field(name="Reason", value=reason[:1024], inline=False)
            if action in {"uprank", "downrank"}:
                embed.add_field(name="Role change", value="**From:** " + (previous_rank.name if previous_rank else "Unknown") + "\n**To:** " + target_role.name, inline=False)
            elif action in {"team_ban", "team_kick"}:
                embed.add_field(name="Removed team roles", value=", ".join(old_role_names)[:1024] or "None", inline=False)
                if action == "team_ban":
                    embed.add_field(name="Duration", value="Permanent" if not duration_seconds else duration_label, inline=True)
                    if duration_seconds:
                        embed.add_field(name="Role restoration", value="Automatic when the ban expires", inline=True)
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

        try:
            asyncio.run_coroutine_threadsafe(apply_action(), _bot.loop).result(timeout=30)
            _audit_dashboard_change(guild.id, "Team Action", actor_id, action + " for member " + member_raw + ": " + reason[:300])
            return redirect(url_for("team_management_dashboard", guild_id=gid, result=action))
        except ValueError as exc:
            return _render("Team action failed", '<section class="card"><h1>Team action failed</h1><p>' + html.escape(str(exc)) + '</p></section>', 400)
        except Exception as exc:
            print("[DASHBOARD] Team action failed: " + type(exc).__name__, flush=True)
            return _render("Team action failed", '<section class="card"><h1>Team action failed</h1><p>Check bot permissions, role order, and channel permissions.</p></section>', 500)

    selected_action = request.args.get("action", "").strip()
    action_labels = {
        "uprank": ("Team Uprank", "Promote a team member to the next higher rank."),
        "downrank": ("Team Downrank", "Move a team member to the next lower rank."),
        "team_ban": ("Team Ban", "Suspend a team member and choose when their previous roles return."),
        "team_kick": ("Team Kick", "Remove team roles only. The member stays in the Discord server."),
    }
    body = '<section class="card"><span class="pill">TEAM MANAGEMENT</span><h1>Team Management</h1><p>Choose what you want to do.</p>'
    if request.args.get("saved"):
        body += '<div class="notice">Team settings saved.</div>'
    if request.args.get("result"):
        body += '<div class="notice">Team action completed and announcement sent.</div>'
    if selected_action not in action_labels and selected_action != "settings" and not selected_action.startswith("setting_"):
        panel = cfg.get("team_management_panel", {}) if isinstance(cfg.get("team_management_panel"), dict) else {}
        if request.args.get("panel_sent"):
            body += '<div class="notice">Team Management panel published or updated in Discord.</div>'
        body += '<h2>Team Actions</h2><div class="grid">'
        for key, (label, description) in action_labels.items():
            body += '<a class="card" style="display:block;text-decoration:none" href="/guild/' + gid + '/team-management?action=' + key + '"><h2>' + label + ' →</h2><p class="muted">' + description + '</p></a>'
        body += '</div><p><a class="button secondary" href="/guild/' + gid + '/team-management?action=settings">⚙️ Team Settings</a></p>'
        if not request.path.startswith("/team-management/"):
            body += '<hr><h2>Discord Embed Panel</h2><p class="muted">Gestalte die Nachricht, wähle den Zielkanal und entscheide, welche Team-Aktionsbuttons erscheinen.</p>'
            body += '<form method="post">' + _csrf_field() + '<input type="hidden" name="team_action" value="publish_panel">'
            body += '<label>Discord channel</label><select name="panel_channel_id" required><option value="">— Select channel —</option>'
            selected_panel_channel = str(panel.get("channel_id") or cfg.get("team_management_channel_id") or "")
            for channel in sorted(guild.text_channels, key=lambda item: item.position):
                chosen = " selected" if str(channel.id) == selected_panel_channel else ""
                body += '<option value="' + str(channel.id) + '"' + chosen + '>#' + html.escape(channel.name) + '</option>'
            body += '</select><label>Embed title</label><input name="panel_title" maxlength="256" value="' + html.escape(str(panel.get("title") or (guild.name + " · Team Management")), quote=True) + '" required>'
            body += '<label>Embed description</label><textarea name="panel_description" maxlength="4000" placeholder="Describe how your team should use these buttons.">' + html.escape(str(panel.get("description") or "")) + '</textarea>'
            body += '<label>Embed color</label><input type="color" name="panel_color" value="' + html.escape(str(panel.get("color") or "#5865F2"), quote=True) + '">'
            enabled = set(panel.get("enabled", ["uprank", "downrank", "team_kick", "team_ban"]))
            for key, label in (("uprank", "⬆️ Team Uprank"), ("downrank", "⬇️ Team Downrank"), ("team_kick", "👢 Team Kick"), ("team_ban", "🔨 Team Ban")):
                checked = " checked" if key in enabled else ""
                body += '<label class="role-option"><input type="checkbox" name="panel_' + key + '"' + checked + '><span>' + label + '</span></label>'
            body += '<button type="submit">💬 Save & publish/update Discord panel</button></form>'
            body += '<p class="muted">In Discord erscheint ein einzelner Button „Open Team Management“. Alle Auswahlen und Aktionen laufen anschließend privat direkt in Discord. Rollen, Rangfolge und Team-Ban-Rolle konfigurierst du unter Team Settings.</p></section>'
        else:
            body += '<p class="muted">Team Actions und Team Settings werden hier separat verwaltet.</p></section>'
        return _render("Team Management · IronWolf", body)
    if selected_action == "settings":
        setting_labels = [
            ("team_roles", "Team Member Roles", "Choose which roles count as team roles."),
            ("high_role", "High Team Role", "Choose the senior team role."),
            ("ban_role", "Team Ban Role", "Choose the role used for Team Bans."),
        ]
        body += '<h2>Team Settings</h2><p class="muted">Choose one setting to edit.</p><div class="grid">'
        for key, label, description in setting_labels:
            body += '<a class="card" style="display:block;text-decoration:none" href="/guild/' + gid + '/team-management?action=setting_' + key + '"><h2>' + label + ' →</h2><p class="muted">' + description + '</p></a>'
        body += '</div>'
    elif selected_action.startswith("setting_"):
        setting = selected_action[len("setting_"):]
        body += '<form method="post">' + _csrf_field() + '<input type="hidden" name="team_action" value="save_one_setting"><input type="hidden" name="setting" value="' + html.escape(setting) + '">'
        if setting == "team_roles":
            body += '<h2>Team Member Roles</h2><p class="muted">Select every role that should count as a team role.</p><div class="role-picker">'
            chosen_team = {str(x) for x in cfg.get("team_role_ids", [])}
            for role_id, role in sorted(roles.items(), key=lambda item: item[1].position, reverse=True):
                checked = " checked" if role_id in chosen_team else ""
                body += '<label class="role-option"><input type="checkbox" name="team_role_ids" value="' + role_id + '"' + checked + '><span>' + html.escape(role.name) + '</span></label>'
            body += '</div>'
        elif setting == "high_role":
            body += '<h2>High Team Role</h2><label>Choose role</label><select name="role_id">' + role_options(cfg.get("high_team_role_id")) + '</select>'
        elif setting == "ban_role":
            body += '<h2>Team Ban Role</h2><label>Choose role</label><select name="role_id">' + role_options(cfg.get("team_ban_role_id")) + '</select>'
        elif setting in {"channel", "channel_uprank", "channel_downrank", "channel_team_ban", "channel_team_kick"}:
            channel_keys = {
                "channel": ("team_management_channel_id", "Fallback Announcement Channel"),
                "channel_uprank": ("team_uprank_channel_id", "Team Uprank Announcement Channel"),
                "channel_downrank": ("team_downrank_channel_id", "Team Downrank Announcement Channel"),
                "channel_team_ban": ("team_ban_announcement_channel_id", "Team Ban Announcement Channel"),
                "channel_team_kick": ("team_kick_announcement_channel_id", "Team Kick Announcement Channel"),
            }
            channel_key, channel_title = channel_keys[setting]
            body += '<h2>' + channel_title + '</h2><label>Choose channel</label><select name="channel_id"><option value="">— Select channel —</option>'
            selected_channel = str(cfg.get(channel_key) or "")
            for channel in sorted(guild.text_channels, key=lambda item: item.position):
                selected = " selected" if str(channel.id) == selected_channel else ""
                body += '<option value="' + str(channel.id) + '"' + selected + '>#' + html.escape(channel.name) + '</option>'
            body += '</select>'
        elif setting == "rank_roles":
            body += '<h2>Rank Roles</h2><p class="muted">Choose the roles in order from highest to lowest. Leave unused positions empty.</p>'
            ladder = [str(x) for x in cfg.get(ladder_key, [])]
            rank_names = ["Highest rank", "Second highest", "Third highest", "Fourth highest", "Fifth highest", "Sixth highest", "Seventh highest", "Lowest rank"]
            for index, rank_name in enumerate(rank_names, start=1):
                chosen = ladder[index - 1] if len(ladder) >= index else ""
                body += '<label>' + rank_name + '</label><select name="rank_' + str(index) + '">' + role_options(chosen) + '</select>'
        else:
            abort(404)
        body += '<button type="submit">Save</button></form>'
    else:
        label, description = action_labels[selected_action]
        body += '<h2>' + label + '</h2><p class="muted">' + description + '</p><form method="post">' + _csrf_field()
        body += '<input type="hidden" name="team_action" value="' + selected_action + '">'
        if selected_action in {"uprank", "downrank"}:
            body += '<label>Old role (will be removed)</label><select name="old_role_id" required>' + role_options("") + '</select>'
            body += '<label>New role (will be assigned)</label><select name="new_role_id" required>' + role_options("") + '</select>'
            body += '<small>Select the member\'s current role and the role they should receive. The old role is removed automatically.</small>'
        channel_key = {
            "uprank": "team_uprank_channel_id",
            "downrank": "team_downrank_channel_id",
            "team_ban": "team_ban_announcement_channel_id",
            "team_kick": "team_kick_announcement_channel_id",
        }[selected_action]
        selected_channel = str(cfg.get(channel_key) or "")
        body += '<label>Announcement channel</label><select name="announcement_channel_id" required><option value="">— Select announcement channel —</option>'
        for channel in sorted(guild.text_channels, key=lambda item: item.position):
            chosen = " selected" if str(channel.id) == selected_channel else ""
            body += '<option value="' + str(channel.id) + '"' + chosen + '>#' + html.escape(channel.name) + '</option>'
        body += '</select>'
        if selected_action == "team_ban":
            body += '<label>Team Ban duration</label><select name="ban_duration"><option value="permanent">Permanent</option><option value="1h">1 hour</option><option value="24h">24 hours</option><option value="7d">7 days</option><option value="30d">30 days</option></select><small>Temporary bans automatically restore the member\'s previous team roles when they expire.</small>'
        body += '<label>Member</label><select name="member_id" required><option value="">— Select member —</option>'
        for member in sorted(guild.members, key=lambda m: m.display_name.casefold()):
            body += '<option value="' + str(member.id) + '">' + html.escape(member.display_name) + ' (' + str(member.id) + ')</option>'
        body += '</select><label>Reason (required)</label><textarea name="reason" maxlength="500" required placeholder="Enter the reason for this action"></textarea>'
        body += '<button type="submit" class="danger">Confirm ' + label + '</button></form>'
    body += '<p><a href="/guild/' + gid + '/team-management">← Back to Team Management menu</a></p>'
    body += '<p class="muted">IronWolf needs Manage Roles and permission to send messages in the selected channel. Its highest role must be above the roles it changes. Team Kick never removes the member from the Discord server.</p></section>'
    return _render("Team Management · IronWolf", body)


_teamlist_refresh_task = None

def _build_teamlist_embeds(guild, matching, cfg):
    """Build a compact role-grouped team list with live Discord presence indicators."""
    page_limit = 3800
    premium_server = guild_has_feature(cfg, "custom_bot")
    selected_role_ids = {int(value) for value in cfg.get("teamlist_role_ids", []) if str(value).isdigit()}
    selected_roles = sorted(
        (role for role in guild.roles if role.id in selected_role_ids),
        key=lambda role: (-role.position, role.name.casefold()),
    )

    status_labels = {
        discord.Status.online: ("🟢", "Online"),
        discord.Status.idle: ("🌙", "Idle"),
        discord.Status.dnd: ("⛔", "Do Not Disturb"),
        discord.Status.offline: ("⚫", "Offline"),
    }
    lines = [
        "Automatically updated every 2 minutes. Live Discord presence is shown.",
        "",
    ]
    unique_members = {member.id: member for member, _ in matching}

    for role in selected_roles:
        role_members = [
            member for member, member_roles in matching
            if any(member_role.id == role.id for member_role in member_roles)
        ]
        role_members.sort(key=lambda member: (member.display_name or member.name).casefold())
        lines.append(f"**{role.name} ({len(role_members)})**")
        if not role_members:
            lines.append("No members have this role.")
        else:
            for member in role_members:
                status = getattr(member, "status", discord.Status.offline)
                emoji, label = status_labels.get(status, ("⚫", "Offline"))
                lines.append(f"{emoji} **{label}** {member.mention}")
        lines.append("")

    lines.append(f"**{len(unique_members)} unique team members** • {guild.name}")

    # Split only between lines so every Discord embed stays within the description limit.
    chunks = []
    current = ""
    for line in lines:
        candidate = current + ("\n" if current else "") + line
        if len(candidate) > page_limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current or not chunks:
        chunks.append(current)

    embeds = []
    for page_index, description in enumerate(chunks, start=1):
        embed = discord.Embed(
            title=f"👥 {guild.name} • Team List" if page_index == 1 else f"👥 {guild.name} • Team List · {page_index}",
            description=description,
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        footer = guild.name + " · Team List · Page "
        embed.set_footer(text=(footer + str(page_index) + "/" + str(len(chunks)))[:2048])
        embeds.append(embed)
    return embeds

async def _teamlist_refresh_loop():
    """Keep the existing published team-list messages synchronized every two minutes."""
    await _bot.wait_until_ready()
    while not _bot.is_closed():
        for guild in list(_bot.guilds):
            try:
                cfg = _guild_config(guild.id)
                message_ids = cfg.get("teamlist_message_ids", [])
                channel_id = cfg.get("teamlist_message_channel_id") or cfg.get("teamlist_channel_id")
                role_ids = {str(value) for value in cfg.get("teamlist_role_ids", [])}
                if not channel_id or not role_ids:
                    continue
                channel = guild.get_channel(int(channel_id))
                if not isinstance(channel, discord.TextChannel):
                    continue

                # Adopt legacy team-list posts that were published before message IDs
                # were stored. This lets the new layout update the old Discord post
                # instead of creating a second, duplicate team list.
                if not message_ids:
                    legacy_messages = []
                    try:
                        async for old_message in channel.history(limit=200, oldest_first=True):
                            if old_message.author.id != _bot.user.id:
                                continue
                            if any(
                                embed.title and "team list" in embed.title.casefold()
                                
                                for embed in old_message.embeds
                            ):
                                legacy_messages.append(old_message)
                    except (discord.Forbidden, discord.HTTPException) as history_exc:
                        print(
                            f"[TEAMLIST] Could not scan old team-list messages in guild {guild.id}: "
                            f"{type(history_exc).__name__}: {history_exc}",
                            flush=True,
                        )
                    if legacy_messages:
                        message_ids = [message.id for message in legacy_messages]
                        cfg["teamlist_message_ids"] = message_ids
                        cfg["teamlist_message_channel_id"] = channel.id
                        _save_json(data_path("config.json"), _config)
                        print(
                            f"[TEAMLIST] Adopted {len(message_ids)} existing team-list message(s) "
                            f"in guild {guild.id}; applying the current layout.",
                            flush=True,
                        )
                # A background refresh must ONLY edit messages that already exist.
                # If no previous list can be identified, wait for an explicit publish action.
                if not message_ids:
                    continue

                # REST fetch_members() omits live presence data. Use the gateway cache instead.
                # It is populated with presence updates when Discord's privileged
                # Members and Presence intents are enabled.
                if not guild.chunked:
                    await guild.chunk(cache=True)
                members = list(guild.members)
                matching = []
                for member in members:
                    member_roles = [role for role in member.roles if str(role.id) in role_ids]
                    if member_roles:
                        matching.append((member, member_roles))
                matching.sort(key=lambda item: (item[0].display_name or item[0].name).casefold())
                embeds = _build_teamlist_embeds(guild, matching, cfg)
                updated_ids = []
                for index, embed in enumerate(embeds):
                    # Never create a new Discord post from the timer. Publishing is
                    # an explicit dashboard action; the timer only edits saved IDs.
                    if index >= len(message_ids):
                        print(
                            f"[TEAMLIST] Skipping extra page {index + 1} in guild {guild.id}; "
                            "no previously published message ID exists for it.",
                            flush=True,
                        )
                        continue
                    try:
                        message = await channel.fetch_message(int(message_ids[index]))
                        await message.edit(embed=embed, content=None, allowed_mentions=discord.AllowedMentions.none())
                        updated_ids.append(message.id)
                    except discord.NotFound:
                        print(
                            f"[TEAMLIST] Saved message {message_ids[index]} is missing in guild {guild.id}; "
                            "not posting a replacement automatically.",
                            flush=True,
                        )
                    except (ValueError, TypeError):
                        print(
                            f"[TEAMLIST] Invalid saved message ID {message_ids[index]} in guild {guild.id}; "
                            "not posting a replacement automatically.",
                            flush=True,
                        )
                # Keep the stored IDs stable, including any extra existing pages.
                # This prevents later refreshes from mistaking the list as unpublished.
                if updated_ids:
                    cfg["teamlist_message_ids"] = message_ids
                    _save_json(data_path("config.json"), _config)
            except Exception as exc:
                print("[TEAMLIST] Auto-refresh failed for guild {}: {}: {}".format(guild.id, type(exc).__name__, exc), flush=True)
        await asyncio.sleep(120)

async def _ensure_teamlist_refresh_task():
    global _teamlist_refresh_task
    if _teamlist_refresh_task is None or _teamlist_refresh_task.done():
        _teamlist_refresh_task = asyncio.create_task(_teamlist_refresh_loop())


async def _teamlist_refresh_on_ready():
    await _ensure_teamlist_refresh_task()
@app.route("/guild/<guild_id>/teamlist", methods=["GET", "POST"])
def teamlist_dashboard(guild_id):
    """Configure team roles and publish matching members to a selected Discord channel."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    valid_roles = {str(role.id): role for role in guild.roles if not role.is_default() and not role.managed}
    valid_channels = {str(channel.id): channel for channel in guild.text_channels}

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        selected = request.form.getlist("teamlist_role_ids")
        if any(value not in valid_roles for value in selected):
            abort(400, "Ungültige Rolle ausgewählt.")
        channel_raw = request.form.get("teamlist_channel_id", "").strip()
        if channel_raw and channel_raw not in valid_channels:
            abort(400, "Bitte einen gültigen Textkanal für die Teamliste auswählen.")
        cfg["teamlist_role_ids"] = sorted(set(selected), key=lambda value: int(value))
        cfg["teamlist_channel_id"] = int(channel_raw) if channel_raw else None
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Teamliste", session.get("user_id"),
            f"{len(cfg['teamlist_role_ids'])} Teamrollen gespeichert; Zielkanal {channel_raw or 'nicht festgelegt'}")

        if request.form.get("teamlist_action") == "publish":
            if not channel_raw:
                abort(400, "Wähle zuerst einen Zielkanal aus und speichere die Einstellungen.")
            if not selected:
                abort(400, "Wähle mindestens eine Rolle aus, um die Teamliste zu senden.")
            try:
                if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
                    raise RuntimeError("Der Bot ist nicht online.")
                target_channel = valid_channels[channel_raw]
                async def _publish_teamlist():
                    members = [member async for member in guild.fetch_members(limit=None)]
                    matching = []
                    selected_set = set(selected)
                    for member in members:
                        matching_roles = [role for role in member.roles if str(role.id) in selected_set]
                        if matching_roles:
                            matching.append((member, matching_roles))
                    matching.sort(key=lambda item: (item[0].display_name or item[0].name).casefold())
                    embeds = _build_teamlist_embeds(guild, matching, cfg)
                    old_ids = cfg.get("teamlist_message_ids", [])
                    old_channel_id = str(cfg.get("teamlist_message_channel_id") or "")
                    message_ids = []
                    for index, embed in enumerate(embeds):
                        message = None
                        if old_channel_id == str(target_channel.id) and index < len(old_ids):
                            try:
                                message = await target_channel.fetch_message(int(old_ids[index]))
                            except (discord.NotFound, ValueError, TypeError):
                                message = None
                        if message is None:
                            message = await target_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                        else:
                            await message.edit(embed=embed, content=None, allowed_mentions=discord.AllowedMentions.none())
                        message_ids.append(message.id)
                    for stale_id in old_ids[len(embeds):] if old_channel_id == str(target_channel.id) else []:
                        try:
                            stale = await target_channel.fetch_message(int(stale_id))
                            await stale.edit(content="Diese Teamlisten-Seite wird nicht mehr benötigt.", embed=None)
                        except (discord.NotFound, ValueError, TypeError):
                            pass
                    cfg["teamlist_message_ids"] = message_ids
                    cfg["teamlist_message_channel_id"] = target_channel.id
                    _save_json(data_path("config.json"), _config)
                    await _ensure_teamlist_refresh_task()
                    return len(matching)
                count = asyncio.run_coroutine_threadsafe(_publish_teamlist(), _bot.loop).result(timeout=90)
                _audit_dashboard_change(guild.id, "Teamliste gesendet", session.get("user_id"),
                    f"{count} Mitglieder nach #{target_channel.name} gesendet")
                return redirect(url_for("teamlist_dashboard", guild_id=gid, sent="1", count=str(count)))
            except Exception as exc:
                print(f"[DASHBOARD] Teamliste konnte für Guild {gid} nicht gesendet werden: {type(exc).__name__}: {exc}", flush=True)
                return _render("Teamliste konnte nicht gesendet werden",
                    '<section class="card"><h1>Teamliste konnte nicht gesendet werden</h1><p>Prüfe, ob der Bot im ausgewählten Kanal Nachrichten senden darf und der Server Members Intent aktiviert ist.</p><p class="muted">Technischer Fehler: ' + html.escape(type(exc).__name__) + '</p><a class="button secondary" href="/guild/' + gid + '/teamlist">Zurück zur Teamliste</a></section>', 500)
        return redirect(url_for("teamlist_dashboard", guild_id=gid, saved="1"))

    selected_roles = {str(value) for value in cfg.get("teamlist_role_ids", [])}
    selected_channel = str(cfg.get("teamlist_channel_id") or "")
    form = '<section class="card"><span class="pill">STAFF LIST</span><h2 style="margin-top:10px">👥 Teamliste erstellen</h2><p class="muted">Wähle einen Zielkanal und markiere die Rollen, deren Mitglieder in der Teamliste erscheinen sollen. Du kannst Rollen direkt suchen, ohne Strg oder Cmd gedrückt zu halten.</p><form method="post">' + _csrf_field()
    channel_options = ['<option value="">— Zielkanal auswählen —</option>']
    for channel in sorted(guild.text_channels, key=lambda item: item.position):
        chosen = " selected" if str(channel.id) == selected_channel else ""
        channel_options.append(f'<option value="{channel.id}"{chosen}>#{html.escape(channel.name)}</option>')
    form += '<label for="teamlist_channel_id">Kanal für die Teamliste</label><select id="teamlist_channel_id" name="teamlist_channel_id">' + "".join(channel_options) + '</select>'
    form += '<label for="teamlist_role_search">Teamrollen auswählen</label><div data-role-picker><div class="select-search-wrap"><input id="teamlist_role_search" data-role-search type="search" placeholder="Search roles…" autocomplete="off" aria-label="Teamrollen durchsuchen"></div><div class="role-picker-tools"><button type="button" class="secondary" data-role-select-visible>Alle sichtbaren auswählen</button><button type="button" class="secondary" data-role-clear>Auswahl leeren</button><span class="selection-summary" data-role-summary>0 selected</span></div><small data-role-count class="select-search-count"></small><div class="role-picker">'
    for role_id, role in sorted(valid_roles.items(), key=lambda item: item[1].position, reverse=True):
        chosen = " checked" if role_id in selected_roles else ""
        role_label = html.escape(role.name)
        role_search = html.escape(role.name.casefold(), quote=True)
        form += f'<label class="role-option" data-search="{role_search}"><input type="checkbox" name="teamlist_role_ids" value="{role_id}"{chosen}><span>{role_label}</span></label>'
    form += '</div></div><div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:16px"><button type="submit" name="teamlist_action" value="save">Einstellungen speichern</button><button type="submit" name="teamlist_action" value="publish">💬 Speichern & Teamliste in Discord senden</button></div></form></section>'

    members_html = '<section class="card"><h2>👥 Vorschau der Teammitglieder</h2>'
    if request.args.get("saved") == "1":
        members_html += '<div class="notice">✅ Teamliste-Einstellungen gespeichert.</div>'
    if request.args.get("sent") == "1":
        members_html += '<div class="notice">✅ Teamliste wurde in Discord gesendet (' + html.escape(request.args.get("count", "0")) + ' Mitglieder).</div>'
    if not selected_roles:
        members_html += '<p class="muted">Wähle oben mindestens eine Rolle aus und speichere die Auswahl, um die Vorschau zu sehen.</p>'
    else:
        try:
            if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
                raise RuntimeError("Der Bot ist nicht bereit, Mitglieder abzurufen.")
            async def _fetch_team_members():
                return [member async for member in guild.fetch_members(limit=None)]
            members = asyncio.run_coroutine_threadsafe(_fetch_team_members(), _bot.loop).result(timeout=45)
            matching = []
            for member in members:
                member_roles = [role for role in member.roles if str(role.id) in selected_roles]
                if member_roles:
                    matching.append((member, member_roles))
            matching.sort(key=lambda item: (item[0].display_name or item[0].name).casefold())
            members_html += f'<p class="muted">{len(matching)} Mitglied(er) mit ausgewählten Rollen gefunden.</p>'
            if matching:
                members_html += '<div class="table-wrap"><table><thead><tr><th>Mitglied</th><th>Status</th><th>Discord-ID</th><th>Ausgewählte Rolle(n)</th></tr></thead><tbody>'
                status_labels = {
                    discord.Status.online: ("🟢", "Online"),
                    discord.Status.idle: ("🌙", "Abwesend"),
                    discord.Status.dnd: ("⛔", "Bitte nicht stören"),
                    discord.Status.offline: ("⚫", "Offline"),
                }
                for member, member_roles in matching[:1000]:
                    display = html.escape(member.display_name or member.name)
                    username = html.escape(str(member))
                    status_emoji, status_label = status_labels.get(getattr(member, "status", discord.Status.offline), ("⚫", "Offline"))
                    role_names = ", ".join(html.escape(role.name) for role in member_roles)
                    members_html += f'<tr><td>{display}<br><small class="muted">@{username}</small></td><td>{status_emoji} {status_label}</td><td><code>{member.id}</code></td><td>{role_names}</td></tr>'
                members_html += '</tbody></table></div>'
                if len(matching) > 1000:
                    members_html += '<p class="muted">Aus Gründen der Ladezeit werden maximal 1.000 Einträge angezeigt.</p>'
            else:
                members_html += '<p class="muted">Kein Mitglied besitzt aktuell eine der ausgewählten Rollen.</p>'
        except Exception as exc:
            print(f"[DASHBOARD] Teamliste konnte Mitglieder für Guild {gid} nicht abrufen: {type(exc).__name__}: {exc}", flush=True)
            members_html += '<div class="notice">Die Mitgliederliste konnte nicht geladen werden. Prüfe, ob der Bot online ist und der privilegierte „Server Members Intent“ im Discord Developer Portal aktiviert ist.</div>'
    members_html += '</section>'
    body = f'<span class="pill">IRONWOLF · TEAMLISTE</span><h1 style="margin-top:12px">👥 Teamliste · {html.escape(guild.name)}</h1><p class="muted">Die Teamliste nutzt die aktuellen Discord-Rollen und zeigt Online-, Abwesend-, Bitte-nicht-stören- und Offline-Status. Die Seite aktualisiert sich automatisch alle 2 Minuten.</p><div class="section-nav"><a href="/guild/{gid}">🏠 Übersicht</a><a href="/guild/{gid}/teamlist">👥 Teamliste</a><a href="/guild/{gid}/isle-roster">🦖 The Isle Spieler</a></div>' + form + members_html + '<script>window.setTimeout(function(){ window.location.reload(); }, 120000);</script>'
    return _render("Teamliste", body)

@app.route("/guild/<guild_id>/verified-accounts", methods=["GET", "POST"])
def guild_verified_accounts(guild_id):
    """Configure gaming account verification choices and publish a panel message."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    platforms = {
        "steam": ("🚂", "Steam"),
        "roblox": ("🟥", "Roblox"),
    }
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        action = request.form.get("action", "save")
        selected = [key for key in platforms if request.form.get("platform_" + key) == "on"]
        channel_ids = {str(channel.id) for channel in guild.text_channels}
        channel_raw = request.form.get("verified_accounts_channel_id", "").strip()
        if channel_raw and channel_raw not in channel_ids:
            abort(400, "Bitte wähle einen gültigen Textkanal.")
        role_ids = {str(role.id) for role in guild.roles}
        role_raws = request.form.getlist("verified_accounts_role_ids")
        role_raws = [raw.strip() for raw in role_raws if raw.strip()]
        if any(raw not in role_ids for raw in role_raws):
            abort(400, "Bitte wähle nur gültige Rollen aus.")
        message_text = request.form.get("verified_accounts_message", "").strip()
        if len(message_text) > 1800:
            abort(400, "Die Nachricht darf höchstens 1800 Zeichen lang sein.")
        cfg["verified_accounts_enabled_platforms"] = selected
        cfg["verified_accounts_channel_id"] = int(channel_raw) if channel_raw else None
        cfg["verified_accounts_role_ids"] = [int(raw) for raw in role_raws]
        cfg["verified_accounts_role_id"] = int(role_raws[0]) if role_raws else None
        cfg["verified_accounts_nickname_enabled"] = request.form.get("nickname_enabled") == "on"
        cfg["verified_accounts_message"] = message_text
        _save_json(data_path("config.json"), _config)

        if action == "send_panel":
            if not channel_raw:
                abort(400, "Wähle zuerst einen Kanal für das Verifizierungs-Panel.")
            if not selected:
                abort(400, "Enablediere mindestens einen Anbieter-Button.")
            if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
                abort(503, "Der Discord-Bot ist gerade nicht verbunden. Bitte versuche es später erneut.")
            channel = guild.get_channel(int(channel_raw))
            if channel is None or not hasattr(channel, "send"):
                abort(400, "Der ausgewählte Kanal ist nicht verfügbar.")
            labels = "\n".join(platforms[key][0] + " **" + platforms[key][1] + "**" for key in selected)
            content = message_text or "Wähle den Gaming-Anbieter aus, dessen Konto du verknüpfen möchtest:"
            embed = discord.Embed(
                title="🎮 Gaming-Account-Verifizierung",
                description=content + "\n\n**Verfügbare Anbieter**\n" + labels,
                color=discord.Color.blurple(),
            )
            embed.set_footer(text="Kontoprüfung muss über sichere, offizielle Kontonachweise erfolgen.")
            try:
                asyncio.run_coroutine_threadsafe(
                    channel.send(embed=embed, view=_GamingAccountVerifyView(selected), allowed_mentions=discord.AllowedMentions.none()),
                    _bot.loop,
                ).result(timeout=20)
            except Exception as exc:
                print(f"[DASHBOARD] Gaming verification panel send failed: {type(exc).__name__}: {exc}", flush=True)
                abort(502, "Die Nachricht konnte nicht gesendet werden. Prüfe die Bot-Berechtigung „Nachrichten senden“ und „Links einbetten“.")
            _audit_dashboard_change(guild.id, "Gaming-Account-Verifizierung", session.get("user_id"),
                "Verifizierungs-Nachricht gesendet; Anbieter: " + ", ".join(selected))
            return redirect(url_for("guild_verified_accounts", guild_id=gid, sent="1"))

        _audit_dashboard_change(guild.id, "Gaming-Account-Verifizierung", session.get("user_id"),
            "Anbieter: " + (", ".join(selected) if selected else "keiner") +
            "; Nickname-Automatik: " + ("an" if cfg["verified_accounts_nickname_enabled"] else "aus"))
        return redirect(url_for("guild_verified_accounts", guild_id=gid, saved="1"))

    selected = set(cfg.get("verified_accounts_enabled_platforms", ["steam", "roblox"]))
    channel_selected = str(cfg.get("verified_accounts_channel_id") or "")
    role_selected_values = cfg.get("verified_accounts_role_ids")
    if role_selected_values is None:
        legacy_selected = cfg.get("verified_accounts_role_id")
        role_selected_values = [legacy_selected] if legacy_selected else []
    role_selected = {str(value) for value in role_selected_values}
    platform_fields = ""
    for key, (emoji, label) in platforms.items():
        checked = " checked" if key in selected else ""
        platform_fields += ('<div class="row"><strong>' + emoji + ' ' + html.escape(label) +
            '</strong><div class="check"><input type="checkbox" id="platform_' + key +
            '" name="platform_' + key + '"' + checked + '><label for="platform_' + key +
            '">Anbieter anzeigen</label></div></div>')
    channel_options = '<option value="">— Kanal auswählen —</option>' + "".join(
        '<option value="' + str(channel.id) + '"' + (' selected' if str(channel.id) == channel_selected else '') +
        '>' + html.escape("#" + channel.name) + '</option>' for channel in guild.text_channels)
    role_options = "".join(
        '<label class="check" style="display:flex;align-items:center;gap:10px;margin:8px 0;padding:10px 12px;border:1px solid var(--border, #444);border-radius:8px">'
        '<input type="checkbox" name="verified_accounts_role_ids" value="' + str(role.id) + '"' +
        (' checked' if str(role.id) in role_selected else '') + '>'
        '<span>' + html.escape(role.name) + '</span></label>'
        for role in guild.roles if not role.is_default() and not role.managed)
    nickname_checked = ' checked' if cfg.get("verified_accounts_nickname_enabled", True) else ''
    notice = ''
    if request.args.get("saved") == "1":
        notice = '<div class="notice">✅ Verifizierungseinstellungen gespeichert.</div>'
    elif request.args.get("sent") == "1":
        notice = '<div class="notice">✅ Die Verifizierungs-Nachricht wurde in den ausgewählten Kanal gesendet.</div>'
    message_value = html.escape(str(cfg.get("verified_accounts_message", "")), quote=False)
    body = (
        '<section class="card"><span class="pill">EIGENE VERIFIZIERUNGS-KATEGORIE</span>'
        '<h1 style="margin-top:12px">🎮 Gaming-Account-Verifizierung</h1>'
        '<p class="muted">Wähle die Anbieter, den Zielkanal und schreibe die Nachricht direkt hier im Dashboard. Mit „Nachricht jetzt senden“ wird sie sofort in Discord veröffentlicht.</p>' + notice +
        '<form method="post">' + _csrf_field() + '<h2>1. Welche Anbieter sollen erscheinen?</h2>' + platform_fields +
        '<h2 style="margin-top:24px">2. Discord-Einstellungen</h2>'
        '<label for="verified_accounts_channel_id">Zielkanal für die Verifizierungs-Nachricht</label>'
        '<select id="verified_accounts_channel_id" name="verified_accounts_channel_id">' + channel_options + '</select>'
        '<label>Rollen nach erfolgreicher Verifizierung <small>Einfach die gewünschten Rollen anklicken – mehrere sind möglich.</small></label>'
        '<div style="max-height:260px;overflow-y:auto;margin:8px 0 18px">' + (role_options or '<p class="muted">Keine auswählbaren Rollen vorhanden.</p>') + '</div>' +
        '<div class="check"><input type="checkbox" id="nickname_enabled" name="nickname_enabled"' + nickname_checked +
        '><label for="nickname_enabled">Discord-Nickname nach erfolgreicher Prüfung auf den Gaming-Namen setzen</label></div>'
        '<h2 style="margin-top:24px">3. Nachrichtentext</h2>'
        '<label for="verified_accounts_message">Text der Discord-Nachricht <small>Maximal 1800 Zeichen; leer lassen für den Standardtext.</small></label>'
        '<textarea id="verified_accounts_message" name="verified_accounts_message" rows="5" maxlength="1800" placeholder="Wähle den Gaming-Anbieter aus, dessen Konto du verknüpfen möchtest:">' + message_value + '</textarea>'
        '<p class="notice">🔐 Niemals Passwörter oder Login-Codes im Discord-Chat abfragen. Die echten Konto-Anmelde- und Verifizierungsabläufe müssen separat eingerichtet sein.</p>'
        '<p class="muted">Steam nutzt Steam OpenID und Roblox benötigt eine konfigurierte OAuth-Anwendung mit exakt passender Redirect-URI in Railway und im Entwicklerportal.</p>'
        '<button type="submit" name="action" value="save">💾 Einstellungen speichern</button> '
        '<button type="submit" name="action" value="send_panel">📨 Nachricht jetzt senden</button> '
        '<a class="button secondary" href="/guild/' + gid + '">Zur Serverübersicht</a></form></section>')
    return _render(guild.name + " · Gaming-Verifizierung", body)


@app.route("/guild/<guild_id>/welcome", methods=["GET", "POST"])
def guild_welcome_settings(guild_id):
    """Dedicated welcome/goodbye settings page with its own validated save action."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    result_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        text_channel_ids = {str(channel.id) for channel in guild.text_channels}
        for key, label in (("welcome_channel", "Welcome-Kanal"), ("goodbye_channel", "Goodbye-Kanal")):
            raw = request.form.get(key, "").strip()
            if raw and raw not in text_channel_ids:
                abort(400, f"{label}: Bitte einen gültigen Textkanal auswählen.")
            cfg[key] = int(raw) if raw else None
        for key, limit in (("welcome_message", 1000), ("leave_message", 1000)):
            value = request.form.get(key, "").strip()
            if len(value) > limit:
                abort(400, f"{key}: maximal {limit} Zeichen.")
            cfg[key] = value
        dm_message = request.form.get("welcome_dm_message", "").strip()
        if len(dm_message) > 1000:
            abort(400, "welcome_dm_message: maximal 1000 Zeichen.")
        cfg["welcome_dm_message"] = dm_message
        for key in ("welcome_bots_enabled", "welcome_dm_enabled", "welcome_embed", "leave_enabled", "leave_embed"):
            cfg[key] = request.form.get(key) == "on"
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Welcome & Goodbye", session.get("user_id"), "Willkommens- und Abschiedseinstellungen gespeichert")
        return redirect(url_for("guild_welcome_settings", guild_id=gid, saved="1"))
    channels = _guild_channels(guild)
    def welcome_options(current):
        values = ['<option value="">— Nicht festgelegt —</option>']
        for channel_id, name in channels:
            selected = " selected" if str(channel_id) == str(current or "") else ""
            values.append(f'<option value="{channel_id}"{selected}>{html.escape(name)}</option>')
        return "".join(values)
    def welcome_check(key, label, help_text=""):
        checked = " checked" if cfg.get(key, False) else ""
        return '<div class="check"><input type="checkbox" id="' + key + '" name="' + key + '"' + checked + '><label for="' + key + '">' + html.escape(label) + '</label></div>' + ('<small class="muted">' + html.escape(help_text) + '</small>' if help_text else '')
    body = '<section class="card"><span class="pill">COMMUNITY · WELCOME</span><h1>👋 Welcome & Goodbye</h1><p>Configure public join messages, optional private welcomes and leave announcements.</p>'
    if request.args.get("saved") == "1":
        body += '<div class="notice">✅ Einstellungen gespeichert.</div>'
    body += '<form method="post">' + _csrf_field()
    body += '<label for="welcome_channel">Öffentlicher Willkommenskanal</label><select id="welcome_channel" name="welcome_channel">' + welcome_options(cfg.get("welcome_channel")) + '</select>'
    body += '<label for="welcome_message">Willkommensnachricht</label><textarea id="welcome_message" name="welcome_message" maxlength="1000" rows="4">' + html.escape(str(cfg.get("welcome_message", ""))) + '</textarea><small class="muted">Platzhalter: {mention}, {user}, {server}, {count}</small>'
    body += welcome_check("welcome_embed", "Willkommensnachricht als Embed senden")
    body += welcome_check("welcome_bots_enabled", "Auch Bot-Konten begrüßen")
    body += welcome_check("welcome_dm_enabled", "Willkommensnachricht zusätzlich privat senden", "Wenn aktiviert, erscheint darunter ein eigenes Nachrichtenfeld für die private Begrüßung.")
    dm_message_value = html.escape(str(cfg.get("welcome_dm_message") or cfg.get("welcome_message", "")))
    dm_hidden = "" if cfg.get("welcome_dm_enabled", False) else " hidden"
    body += '<div id="welcome-dm-message-wrap"' + dm_hidden + '><label for="welcome_dm_message">Private DM-Willkommensnachricht</label><textarea id="welcome_dm_message" name="welcome_dm_message" maxlength="1000" rows="4">' + dm_message_value + '</textarea><small class="muted">Diese Nachricht wird nur per DM gesendet. Platzhalter: {mention}, {user}, {server}, {count}</small></div>'
    body += '<script>(function(){const toggle=document.getElementById("welcome_dm_enabled");const field=document.getElementById("welcome-dm-message-wrap");if(toggle&&field){const update=()=>{field.hidden=!toggle.checked;};toggle.addEventListener("change",update);update();}})();</script>'
    body += '<hr><h2>Goodbye</h2><label for="goodbye_channel">Abschiedskanal</label><select id="goodbye_channel" name="goodbye_channel">' + welcome_options(cfg.get("goodbye_channel")) + '</select>'
    body += '<label for="leave_message">Abschiedsnachricht</label><textarea id="leave_message" name="leave_message" maxlength="1000" rows="4">' + html.escape(str(cfg.get("leave_message", ""))) + '</textarea><small class="muted">Platzhalter: {user}, {server}, {count}</small>'
    body += welcome_check("leave_enabled", "Abschiedsnachrichten aktivieren")
    body += welcome_check("leave_embed", "Abschiedsnachricht als Embed senden")
    body += '<button type="submit">💾 Welcome-Einstellungen speichern</button></form></section>'
    body += '<p class="muted">Hinweis: Der Bot benötigt im gewählten Kanal die Berechtigung „Kanal ansehen“ und „Nachrichten senden“.</p>'
    return _render(guild.name + " · Welcome & Goodbye", body)


@app.route("/guild/<guild_id>/ausweis", methods=["GET", "POST"])
def guild_ausweis_settings(guild_id):
    """Configure the custom questions printed on each member's RP ID card."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    defaults = [
        {"label": "RP-Name", "placeholder": "Dein RP-Name", "required": True},
        {"label": "Roblox User-ID", "placeholder": "Deine numerische Roblox-ID", "required": True},
        {"label": "Stats", "placeholder": "Deine Stats", "required": False},
        {"label": "Haustiere", "placeholder": "z. B. Ja / Nein", "required": False},
    ]
    questions = cfg.get("ausweis_questions")
    if not isinstance(questions, list) or not questions:
        questions = defaults
    questions = (questions + [{}] * 5)[:5]
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        updated = []
        for index in range(1, 6):
            label = request.form.get(f"ausweis_label_{index}", "").strip()
            placeholder = request.form.get(f"ausweis_placeholder_{index}", "").strip()
            required = request.form.get(f"ausweis_required_{index}") == "on"
            if not label:
                if placeholder or required:
                    abort(400, f"Frage {index}: Bitte gib eine Überschrift ein oder entferne die übrigen Angaben.")
                continue
            if len(label) > 45 or len(placeholder) > 100:
                abort(400, f"Frage {index}: Überschrift maximal 45, Beschreibung maximal 100 Zeichen.")
            updated.append({
                "label": label,
                "placeholder": placeholder,
                "required": required,
            })
        if not updated:
            abort(400, "Lege mindestens eine Frage für den Ausweis fest.")
        raw_output_channel = request.form.get("ausweis_channel", "").strip()
        raw_panel_channel = request.form.get("ausweis_panel_channel", "").strip()
        output_channel = guild.get_channel(int(raw_output_channel)) if raw_output_channel.isdigit() else None
        panel_channel = guild.get_channel(int(raw_panel_channel)) if raw_panel_channel.isdigit() else None
        if not isinstance(output_channel, discord.TextChannel):
            abort(400, "Bitte wähle einen gültigen Kanal für fertige Ausweisbilder.")
        if not isinstance(panel_channel, discord.TextChannel):
            abort(400, "Bitte wähle einen gültigen Kanal für das Ausweis-Panel.")
        cfg["ausweis_questions"] = updated
        cfg["ausweis_channel"] = output_channel.id
        cfg["ausweis_panel_channel"] = panel_channel.id
        _save_json(data_path("config.json"), _config)

        async def publish_panel():
            if guild.me is None:
                raise RuntimeError("Der Bot ist auf diesem Server nicht verfügbar.")
            permissions = panel_channel.permissions_for(guild.me)
            missing = [name for name, allowed in (
                ("Kanal ansehen", permissions.view_channel),
                ("Nachrichten senden", permissions.send_messages),
                ("Links einbetten", permissions.embed_links),
            ) if not allowed]
            if missing:
                raise RuntimeError("Dem Bot fehlen im Panel-Kanal diese Rechte: " + ", ".join(missing))
            from ausweis import AusweisPanelView
            embed = discord.Embed(
                title="🪪 Digitalen RP-Ausweis beantragen",
                description="Klicke auf **Ausweis beantragen**. Das Formular wird dir privat per DM geschickt. Dein fertiger Ausweis wird als Bild im ausgewählten Kanal und zusätzlich per DM veröffentlicht.",
                color=discord.Color.from_rgb(44, 101, 232),
            )
            embed.set_footer(text="Bloodfang RP · Digitales Ausweissystem")
            view = AusweisPanelView(_bot, guild.id, output_channel.id)
            message = None
            previous_id = cfg.get("ausweis_panel_message_id")
            if previous_id:
                try:
                    message = await panel_channel.fetch_message(int(previous_id))
                    await message.edit(embed=embed, view=view)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
                    message = None
            if message is None:
                message = await panel_channel.send(embed=embed, view=view)
            cfg["ausweis_panel_message_id"] = message.id
            _save_json(data_path("config.json"), _config)
            panel_path = data_path("ausweis_panels.json")
            try:
                panels = json.loads(panel_path.read_text(encoding="utf-8"))
                if not isinstance(panels, list):
                    panels = []
            except (OSError, json.JSONDecodeError):
                panels = []
            panels = [item for item in panels if str(item.get("guild_id")) != str(guild.id)]
            panels.append({"guild_id": guild.id, "channel_id": output_channel.id, "output_channel_id": output_channel.id, "panel_channel_id": panel_channel.id})
            panel_path.write_text(json.dumps(panels, ensure_ascii=False, indent=2), encoding="utf-8")
            _bot.add_view(view, message_id=message.id)
            return message.id

        if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
            abort(503, "Der Discord-Bot ist gerade nicht verbunden. Die Fragen wurden gespeichert; bitte speichere erneut, sobald der Bot online ist.")
        try:
            future = asyncio.run_coroutine_threadsafe(publish_panel(), _bot.loop)
            panel_message_id = future.result(timeout=20)
        except Exception as exc:
            print(f"[DASHBOARD] RP ID panel publish failed for guild {guild.id}: {type(exc).__name__}: {exc}", flush=True)
            abort(502, "Die Fragen wurden gespeichert, aber das Panel konnte nicht gesendet werden. Prüfe die Bot-Rechte im gewählten Kanal und versuche erneut zu speichern.")
        _audit_dashboard_change(guild.id, "RP-Ausweissystem", session.get("user_id"),
            "Ausweisfragen und getrennte Ausweis-Kanäle aktualisiert: " + panel_channel.name + " / " + output_channel.name)
        return redirect(url_for("guild_ausweis_settings", guild_id=gid, saved="1"))
    def channel_options(current):
        values = ['<option value="">— Kanal auswählen —</option>']
        for text_channel in guild.text_channels:
            selected = " selected" if str(text_channel.id) == str(current or "") else ""
            values.append(f'<option value="{text_channel.id}"{selected}>{html.escape(text_channel.name)}</option>')
        return "".join(values)
    body = '<section class="card"><span class="pill">RP · IDENTITÄT</span><h1 style="margin-top:12px">🪪 Digitaler RP-Ausweis</h1><p>Lege fest, welche Fragen Mitglieder beim Antrag beantworten. Die jeweilige Überschrift erscheint später direkt als Feldtitel auf dem Ausweisbild. Wähle getrennt den Kanal für das Antrags-Panel und den Kanal, in dem fertige Ausweisbilder veröffentlicht werden. Beim Speichern wird das Panel im Panel-Kanal erstellt oder aktualisiert.</p>'
    if request.args.get("saved") == "1":
        body += '<div class="notice">✅ Die Ausweisfragen wurden gespeichert. Neue Anträge verwenden ab sofort diese Felder.</div>'
    body += '<form method="post">' + _csrf_field()
    body += '<label for="ausweis_panel_channel">Kanal für das Ausweis-Panel (Button „Ausweis beantragen“)</label><select id="ausweis_panel_channel" name="ausweis_panel_channel" required>' + channel_options(cfg.get("ausweis_panel_channel") or cfg.get("ausweis_channel")) + '</select>'
    body += '<label for="ausweis_channel">Kanal für fertige Ausweisbilder</label><select id="ausweis_channel" name="ausweis_channel" required>' + channel_options(cfg.get("ausweis_channel")) + '</select>'
    for index, item in enumerate(questions, 1):
        item = item if isinstance(item, dict) else {}
        label = html.escape(str(item.get("label", "")), quote=True)
        placeholder = html.escape(str(item.get("placeholder", "")), quote=True)
        checked = " checked" if item.get("required", False) else ""
        body += (
            f'<div style="border:1px solid var(--border);border-radius:12px;padding:14px;margin:14px 0">'
            f'<h3>Frage {index}</h3>'
            f'<label for="ausweis_label_{index}">Überschrift auf dem Ausweis</label>'
            f'<input id="ausweis_label_{index}" name="ausweis_label_{index}" maxlength="45" value="{label}" placeholder="z. B. Roblox User-ID">'
            f'<label for="ausweis_placeholder_{index}">Hinweis im Formular</label>'
            f'<input id="ausweis_placeholder_{index}" name="ausweis_placeholder_{index}" maxlength="100" value="{placeholder}" placeholder="z. B. Deine numerische Roblox-ID">'
            f'<div class="check"><input type="checkbox" id="ausweis_required_{index}" name="ausweis_required_{index}"{checked}><label for="ausweis_required_{index}">Pflichtfeld</label></div>'
            f'</div>'
        )
    body += '<p class="muted">Beispiel: Überschrift „Haustiere“, Antwort „Ja“. Auf dem Ausweis steht dann unter HAUSTIERE der Wert JA. Für Roblox User-ID wird eine rein numerische Antwort geprüft.</p>'
    body += '<button type="submit">💾 Ausweisfragen speichern</button> <a class="button secondary" href="/guild/' + gid + '">Zur Serverübersicht</a></form></section>'
    return _render(guild.name + " · RP-Ausweis", body)


@app.route("/guild/<guild_id>/temporary-voice", methods=["GET", "POST"])
def guild_temporary_voice_settings(guild_id):
    """Dedicated temporary voice settings page with a validated save action."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        voice_ids = {str(channel.id) for channel in guild.voice_channels}
        category_ids = {str(category.id) for category in guild.categories}
        raw_trigger = request.form.get("tempvoice_trigger", "").strip()
        raw_category = request.form.get("tempvoice_category", "").strip()
        if raw_trigger and raw_trigger not in voice_ids:
            abort(400, "Bitte einen gültigen Voice-Trigger auswählen.")
        if raw_category and raw_category not in category_ids:
            abort(400, "Bitte eine gültige Zielkategorie auswählen.")
        cfg["tempvoice_trigger"] = int(raw_trigger) if raw_trigger else None
        cfg["tempvoice_category"] = int(raw_category) if raw_category else None
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Temporary Voice", session.get("user_id"), "Voice-Trigger und Zielkategorie gespeichert")
        return redirect(url_for("guild_temporary_voice_settings", guild_id=gid, saved="1"))
    voice_options = ['<option value="">— Nicht festgelegt —</option>']
    for channel in guild.voice_channels:
        selected = " selected" if str(channel.id) == str(cfg.get("tempvoice_trigger") or "") else ""
        voice_options.append(f'<option value="{channel.id}"{selected}>{html.escape(channel.name)}</option>')
    category_options = ['<option value="">— Kategorie des Trigger-Kanals verwenden —</option>']
    for category in guild.categories:
        selected = " selected" if str(category.id) == str(cfg.get("tempvoice_category") or "") else ""
        category_options.append(f'<option value="{category.id}"{selected}>{html.escape(category.name)}</option>')
    body = '<section class="card"><span class="pill">VOICE · AUTOMATION</span><h1>🔊 Temporary Voice</h1><p>Members join the trigger channel to receive their own temporary voice room. Empty rooms are automatically deleted.</p>'
    if request.args.get("saved") == "1":
        body += '<div class="notice">✅ Einstellungen gespeichert.</div>'
    body += '<form method="post">' + _csrf_field()
    body += '<label for="tempvoice_trigger">Trigger-Voice-Kanal</label><select id="tempvoice_trigger" name="tempvoice_trigger">' + "".join(voice_options) + '</select>'
    body += '<label for="tempvoice_category">Zielkategorie für neue Räume</label><select id="tempvoice_category" name="tempvoice_category">' + "".join(category_options) + '</select>'
    body += '<p class="muted">Wenn keine Kategorie gewählt wird, übernimmt der neue Raum die Kategorie des Trigger-Kanals. Der Bot benötigt „Kanäle verwalten“, „Kanäle ansehen“, „Verbinden“ und „Mitglieder verschieben“.</p>'
    body += '<button type="submit">💾 Temporary-Voice-Einstellungen speichern</button></form></section>'
    return _render(guild.name + " · Temporary Voice", body)


@app.route("/guild/<guild_id>/rp-control", methods=["GET", "POST"])
def guild_rp_control(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    rp_cfg = cfg.get("rp_panel") if isinstance(cfg.get("rp_panel"), dict) else {}
    notice = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "Security check failed. Please reload the page.")
        channel_id = request.form.get("channel_id", "").strip()
        role_id = request.form.get("role_id", "").strip()
        ping_role_id = request.form.get("ping_role_id", "").strip()
        title = request.form.get("embed_title", "Roleplay Status").strip()[:256]
        description = request.form.get("embed_description", "Use the buttons below to announce when roleplay starts or stops.").strip()[:4000]
        start_message = request.form.get("start_message", "Roleplay is now starting!").strip()[:1800]
        stop_message = request.form.get("stop_message", "Roleplay has ended.").strip()[:1800]
        link_label = request.form.get("link_label", "").strip()[:80]
        link_url = request.form.get("link_url", "").strip()[:500]
        if not channel_id.isdigit() or int(channel_id) not in {c.id for c in guild.text_channels}:
            abort(400, "Please select a valid text channel.")
        if not role_id.isdigit() or int(role_id) not in {r.id for r in guild.roles if not r.is_default() and not r.managed}:
            abort(400, "Please select a valid permission role.")
        if ping_role_id and (not ping_role_id.isdigit() or int(ping_role_id) not in {r.id for r in guild.roles if not r.is_default() and not r.managed}):
            abort(400, "Please select a valid role to ping.")
        if not title:
            abort(400, "The embed title cannot be empty.")
        if link_url and not re.match(r"^https://", link_url, re.IGNORECASE):
            abort(400, "The link button must use a valid HTTPS URL.")
        if bool(link_label) != bool(link_url):
            abort(400, "Enter both a link button label and its HTTPS URL.")
        if not _bot or not _bot.is_ready() or not _bot.loop.is_running():
            abort(503, "IronWolf is not ready. Please try again shortly.")
        import concurrent.futures
        future = asyncio.run_coroutine_threadsafe(
            _bot.send_rp_panel(guild.id, int(channel_id), int(role_id), title, description, start_message, stop_message, link_label, link_url, ping_role_id),
            _bot.loop,
        )
        try:
            result = future.result(timeout=25)
        except concurrent.futures.TimeoutError:
            abort(504, "Discord took too long to send the panel. Check the channel before trying again.")
        except Exception as exc:
            print(f"[RP PANEL] Could not send panel for guild {gid}: {type(exc).__name__}: {exc}", flush=True)
            abort(502, "The RP panel could not be sent. Check the bot's permissions in the selected channel.")
        notice = '<div class="notice">✅ RP control panel sent to <strong>#' + html.escape(result["channel_name"]) + '</strong>.</div>'
        rp_cfg = cfg.get("rp_panel", {})
    channel_options = ''.join(
        '<option value="' + str(channel_id) + '"' + (' selected' if str(rp_cfg.get("channel_id", "")) == str(channel_id) else '') + '>#' + html.escape(name) + '</option>'
        for channel_id, name in _guild_channels(guild)
    )
    role_options = ''.join(
        '<option value="' + str(role_id) + '"' + (' selected' if str(rp_cfg.get("role_id", "")) == str(role_id) else '') + '>' + html.escape(name) + '</option>'
        for role_id, name in _guild_roles(guild)
    )
    body = (
        '<section class="card"><h1>🎭 RP Start / Stop</h1>'
        '<p>Create an RP control panel with start and stop buttons. Only members with the selected role can change the RP status. Customize both announcements and add one optional URL button.</p>'
        + notice +
        '<form method="post">' + _csrf_field() +
        '<label>Announcement channel</label><select name="channel_id" required>' + channel_options + '</select>' +
        '<label>Role allowed to use RP buttons</label><select name="role_id" required>' + role_options + '</select>' +
        '<label>Role to ping when RP starts or stops (optional)</label><select name="ping_role_id"><option value="">Do not ping a role</option>' + ''.join('<option value="' + str(rid) + '"' + (' selected' if str(rp_cfg.get("ping_role_id") or "") == str(rid) else '') + '>' + html.escape(rname) + '</option>' for rid, rname in _guild_roles(guild)) + '</select>' +
        '<label>Panel embed title</label><input name="embed_title" maxlength="256" value="' + html.escape(str(rp_cfg.get("title", "Roleplay Status")), quote=True) + '" required>' +
        '<label>Panel embed description</label><textarea name="embed_description" maxlength="4000" rows="3">' + html.escape(str(rp_cfg.get("description", "Use the buttons below to announce when roleplay starts or stops."))) + '</textarea>' +
        '<label>Message posted when RP starts</label><textarea name="start_message" maxlength="1800" rows="2">' + html.escape(str(rp_cfg.get("start_message", "Roleplay is now starting!"))) + '</textarea>' +
        '<label>Message posted when RP stops</label><textarea name="stop_message" maxlength="1800" rows="2">' + html.escape(str(rp_cfg.get("stop_message", "Roleplay has ended."))) + '</textarea>' +
        '<h2>Optional link button</h2><label>Button label</label><input name="link_label" maxlength="80" value="' + html.escape(str(rp_cfg.get("link_label", "")), quote=True) + '" placeholder="e.g. RP Rules">' +
        '<label>Button URL (HTTPS)</label><input type="url" name="link_url" maxlength="500" value="' + html.escape(str(rp_cfg.get("link_url", "")), quote=True) + '" placeholder="https://example.com/rules">' +
        '<button type="submit">📨 Send RP control panel</button></form>' +
        '<p class="muted">You can edit these settings and send a new panel. Existing panels remain active and use the latest permission role.</p>'
        '</section>'
    )
    return _render("RP Start / Stop · IronWolf", body)


@app.route("/guild/<guild_id>", methods=["GET", "POST"])
def guild_page(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        action = request.form.get("action", "")
        if action in {"notruf_hamburg_save", "notruf_hamburg_test"}:
            actor = guild.get_member(int(session.get("user_id", "0")))
            if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
                abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
            notruf_cfg = cfg.get("notruf_hamburg") if isinstance(cfg.get("notruf_hamburg"), dict) else {}
            if action == "notruf_hamburg_test":
                webhook_url = str(notruf_cfg.get("webhook_url", "")).strip()
                selected_channel = str(notruf_cfg.get("channel_id") or "")
            else:
                webhook_url = request.form.get("notruf_webhook_url", "").strip()
                selected_channel = request.form.get("notruf_channel_id", "").strip()
                if request.form.get("remove_notruf_webhook") == "on":
                    cfg.pop("notruf_hamburg", None)
                    _save_json(data_path("config.json"), _config)
                    _audit_dashboard_change(guild.id, "Notruf Hamburg", session.get("user_id"), "Webhook-Konfiguration entfernt")
                    return redirect(url_for("guild_page", guild_id=gid, section="channels", saved="notruf_removed") + "#notruf-hamburg")
                if not webhook_url:
                    webhook_url = str(notruf_cfg.get("webhook_url", "")).strip()
            if not webhook_url:
                abort(400, "Bitte füge zuerst den Notruf-Hamburg-Discord-Webhook ein.")
            parsed_webhook = urlparse(webhook_url)
            if (parsed_webhook.scheme != "https" or parsed_webhook.hostname not in {"discord.com", "www.discord.com", "discordapp.com", "www.discordapp.com"}
                    or not re.fullmatch(r"/api/webhooks/\d+/[A-Za-z0-9._-]+", parsed_webhook.path)
                    or parsed_webhook.query or parsed_webhook.fragment):
                abort(400, "Bitte füge eine gültige Discord-Webhook-URL ein.")
            if not selected_channel:
                abort(400, "Bitte wähle den Zielkanal aus.")
            target_channel = guild.get_channel(int(selected_channel)) if selected_channel.isdigit() else None
            if not isinstance(target_channel, discord.TextChannel):
                abort(400, "Bitte wähle einen gültigen Textkanal dieses Servers.")
            try:
                webhook_response = requests.get(webhook_url, timeout=8)
                webhook_response.raise_for_status()
                webhook_data = webhook_response.json()
            except (requests.RequestException, ValueError):
                abort(400, "Der Discord-Webhook ist ungültig oder momentan nicht erreichbar.")
            if str(webhook_data.get("guild_id") or "") != gid:
                abort(400, "Dieser Webhook gehört nicht zu diesem Discord-Server.")
            if str(webhook_data.get("channel_id") or "") != str(target_channel.id):
                abort(400, "Der ausgewählte Kanal stimmt nicht mit dem Kanal überein, an den dieser Discord-Webhook gebunden ist. Wähle den zugehörigen Kanal.")
            if action == "notruf_hamburg_test":
                try:
                    test_response = requests.post(webhook_url, json={"content": "✅ **IronWolf · Notruf Hamburg** – Webhook-Verbindung erfolgreich getestet.", "allowed_mentions": {"parse": []}}, timeout=8)
                    test_response.raise_for_status()
                except requests.RequestException:
                    abort(502, "Der Test konnte nicht über den Discord-Webhook gesendet werden.")
                return redirect(url_for("guild_page", guild_id=gid, section="channels", saved="notruf_test") + "#notruf-hamburg")
            cfg["notruf_hamburg"] = {"enabled": True, "webhook_url": webhook_url, "channel_id": target_channel.id, "webhook_name": str(webhook_data.get("name") or "Notruf Hamburg")[:100]}
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Notruf Hamburg", session.get("user_id"), "Discord-Webhook und Zielkanal gespeichert")
            return redirect(url_for("guild_page", guild_id=gid, section="channels", saved="notruf_saved") + "#notruf-hamburg")
        if action == "server_logs_simple":
            actor = guild.get_member(int(session.get("user_id", "0")))
            if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
                abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
            enabled = request.form.get("enabled") == "on"
            all_in_one = request.form.get("all_in_one") == "on"
            channel_raw = request.form.get("channel_id", "").strip()
            valid_text_ids = {str(channel.id) for channel in guild.text_channels}
            if channel_raw and channel_raw not in valid_text_ids:
                abort(400, "Bitte wähle einen gültigen Textkanal.")
            category_keys = ("messages", "members", "roles", "voice", "channels", "invites", "emojis", "threads", "webhooks", "integrations", "server")
            category_channels = {}
            for key in category_keys:
                raw_channel = request.form.get("log_channel:" + key, "").strip()
                if raw_channel and raw_channel not in valid_text_ids:
                    abort(400, "Bitte wähle für jede Log-Kategorie einen gültigen Textkanal.")
                category_channels[key] = int(raw_channel) if raw_channel.isdigit() else None
            if enabled and all_in_one and not channel_raw:
                abort(400, "Wähle den gemeinsamen Log-Kanal aus.")
            log_path = data_path("server_logs.json")
            try:
                log_db = json.loads(log_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                log_db = {}
            categories = {key: request.form.get("log_category:" + key) == "on" for key in category_keys}
            log_db[gid] = {
                "enabled": enabled,
                "all_in_one": all_in_one,
                "channel_id": int(channel_raw) if channel_raw.isdigit() else None,
                "channels": category_channels,
                "categories": categories,
            }
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(json.dumps(log_db, ensure_ascii=False, indent=2), encoding="utf-8")
            _audit_dashboard_change(guild.id, "Server Logs", session.get("user_id"),
                                    "Server-Logs " + ("aktiviert" if enabled else "deaktiviert"))
            return redirect(url_for("guild_page", guild_id=gid, section="channels", saved="1") + "#logging-settings")
        if action == "modules":
            disabled = set(cfg.get("disabled_modules", []))
            valid_modules = {item["name"] for item in _module_records(guild.id)}
            for name in valid_modules:
                if request.form.get("module:" + name) == "on":
                    disabled.discard(name)
                else:
                    disabled.add(name)
            cfg["disabled_modules"] = sorted(disabled)
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Modul-Manager", session.get("user_id"), "Enablede Module: " + ", ".join(sorted(valid_modules - disabled)))
            return redirect(url_for("guild_page", guild_id=gid, section="modules"))
        if action == "settings":
            # Keep the in-memory configuration unchanged if persistence fails.
            import copy
            original_cfg = copy.deepcopy(cfg)
            try:
                settings_section = request.form.get("settings_section", "general")
                if settings_section == "general":
                    # Missing flag is treated as enabled for legacy servers; new servers explicitly start disabled.
                    cfg["bot_enabled"] = request.form.get("bot_enabled") == "on"
                    selected_bot_language = request.form.get("bot_language", "auto").strip().lower()
                    if selected_bot_language not in {"auto", "en", "de"}:
                        abort(400, "Please select a supported bot language.")
                    cfg["bot_language"] = selected_bot_language
                    # Welcome and goodbye destinations are configured in the Welcome module.
                    text_channel_ids = {str(item.id) for item in guild.text_channels}
                    for key, label in (("welcome_channel", "Welcome channel"), ("goodbye_channel", "Goodbye channel")):
                        raw_channel_id = request.form.get(key, "").strip()
                        if raw_channel_id and raw_channel_id not in text_channel_ids:
                            abort(400, f"{label}: Please select a valid text channel.")
                        cfg[key] = int(raw_channel_id) if raw_channel_id else None
                    for key, meta in TEXT_SETTINGS.items():
                        if key in request.form:
                            value = request.form.get(key, "").strip()
                            if len(value) > meta["max_length"]:
                                abort(400, f"{meta['label']} is too long.")
                            cfg[key] = value
                    for key in ("welcome_bots_enabled", "welcome_dm_enabled", "welcome_embed", "leave_enabled", "leave_embed"):
                        cfg[key] = request.form.get(key) == "on"
                    numeric_settings = {
                        "automod_threshold": (3, 20, 6),
                        "automod_window_seconds": (3, 30, 8),
                        "automod_timeout_minutes": (1, 60, 2),
                    }
                    for key, (minimum, maximum, default) in numeric_settings.items():
                        try:
                            value = int(request.form.get(key, str(cfg.get(key, default))).strip())
                        except (TypeError, ValueError):
                            abort(400, f"{key}: Bitte eine ganze Zahl eingeben.")
                        if not minimum <= value <= maximum:
                            abort(400, f"{key} muss zwischen {minimum} und {maximum} liegen.")
                        cfg[key] = value
                    requested_invite_tracker = request.form.get("invite_tracker_enabled") == "on"
                    cfg["invite_tracker_enabled"] = requested_invite_tracker
                    invite_channel_raw = request.form.get("invite_log_channel", "").strip()
                    valid_text_channel_ids = {str(item.id) for item in guild.text_channels}
                    if invite_channel_raw and invite_channel_raw not in valid_text_channel_ids:
                        abort(400, "Bitte einen gültigen Invite-Tracker-Logkanal auswählen.")
                    cfg["invite_log_channel"] = int(invite_channel_raw) if invite_channel_raw else None
                channel_ids = {str(item.id) for item in guild.text_channels}
                category_ids = {str(item.id) for item in guild.categories}
                role_ids = {str(item.id) for item in guild.roles}
                if settings_section == "timezone":
                    selected_timezone = request.form.get("bot_timezone", "UTC").strip()
                    allowed_timezones = {"UTC", "Europe/Vienna", "Europe/Berlin", "Europe/London", "Europe/Paris", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "Asia/Dubai", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney"}
                    if selected_timezone not in allowed_timezones:
                        abort(400, "Ungültige Zeitzone ausgewählt.")
                    ZoneInfo(selected_timezone)
                    cfg["bot_timezone"] = selected_timezone
                    selected_bot_language = request.form.get("bot_language", cfg.get("bot_language", "auto")).strip().lower()
                    if selected_bot_language not in {"auto", "en", "de"}:
                        abort(400, "Please select a supported bot language.")
                    cfg["bot_language"] = selected_bot_language
                if settings_section == "channels":
                    for key in CHANNEL_SETTINGS:
                        if key not in request.form:
                            continue
                        raw = request.form.get(key, "").strip()
                        allowed_ids = category_ids if key == "ticket_category" else channel_ids
                        if raw and raw not in allowed_ids:
                            abort(400, "Ungültiger Kanal oder ungültige Kategorie ausgewählt.")
                        cfg[key] = int(raw) if raw else None
                if settings_section == "security":
                    if "protection_logs_enabled" in request.form:
                        cfg["protection_logs_enabled"] = request.form.get("protection_logs_enabled") == "on"
                    if "protection_log_channel_id" in request.form:
                        raw_global_log = request.form.get("protection_log_channel_id", "").strip()
                        if raw_global_log and raw_global_log not in channel_ids:
                            abort(400, "Select a valid global protection log channel.")
                        cfg["protection_log_channel_id"] = int(raw_global_log) if raw_global_log else None
                    if "protection_alert_role_id" in request.form:
                        raw_alert_role = request.form.get("protection_alert_role_id", "").strip()
                        if raw_alert_role and raw_alert_role not in role_ids:
                            abort(400, "Select a valid protection alert role.")
                        cfg["protection_alert_role_id"] = int(raw_alert_role) if raw_alert_role else None
                    log_systems = ("automod", "anti_spam", "anti_flood", "anti_scam", "anti_invite", "anti_link", "ping", "anti_alt", "anti_raid", "anti_nuke", "verification", "lockdown", "backup")
                    if not isinstance(cfg.get("protection_log_channels"), dict):
                        cfg["protection_log_channels"] = {}
                    for log_system in log_systems:
                        field = f"protection_log_{log_system}"
                        if field in request.form:
                            raw_log = request.form.get(field, "").strip()
                            if raw_log and raw_log not in channel_ids:
                                abort(400, f"Select a valid log channel for {log_system}.")
                            if raw_log:
                                cfg["protection_log_channels"][log_system] = int(raw_log)
                            else:
                                cfg["protection_log_channels"].pop(log_system, None)
                    protection_module = request.form.get("protection_module", "").strip()
                    valid_protection_modules = {"automod", "anti_scam", "anti_invite", "anti_link", "ping", "anti_alt", "anti_raid", "anti_nuke", "security_log"}
                    if protection_module and protection_module not in valid_protection_modules:
                        abort(400, "Ungültiges Schutzmodul.")
                    if protection_module == "automod":
                        cfg["automod_enabled"] = request.form.get("automod_enabled") == "on"
                        for key, minimum, maximum, default in (("automod_threshold", 3, 20, 6), ("automod_window_seconds", 3, 30, 8), ("automod_timeout_minutes", 1, 60, 2)):
                            try:
                                value = int(request.form.get(key, str(cfg.get(key, default))).strip())
                            except (TypeError, ValueError):
                                abort(400, f"{key}: Bitte eine ganze Zahl eingeben.")
                            if not minimum <= value <= maximum:
                                abort(400, f"{key} muss zwischen {minimum} und {maximum} liegen.")
                            cfg[key] = value
                    if protection_module == "anti_invite":
                        cfg["invite_link_protection_enabled"] = request.form.get("invite_link_protection_enabled") == "on"
                    if protection_module == "anti_scam":
                        cfg["scam_link_protection_enabled"] = request.form.get("scam_link_protection_enabled") == "on"
                        domains = []
                        for domain in request.form.get("link_blocked_domains", "").splitlines():
                            domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
                            if domain and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain) and domain not in domains:
                                domains.append(domain)
                        if len(domains) > 100:
                            abort(400, "Es können maximal 100 gesperrte Domains gespeichert werden.")
                        cfg["link_blocked_domains"] = domains
                    if protection_module == "anti_link":
                        cfg["link_protection_enabled"] = request.form.get("link_protection_enabled") == "on"
                        cfg["webhook_link_protection_enabled"] = request.form.get("webhook_link_protection_enabled") == "on"
                    for key in ("anti_nuke_enabled", "anti_raid_enabled"):
                        if key in request.form:
                            cfg[key] = request.form.get(key) == "on"
                    action_settings = {
                        "anti_spam_action": "timeout",
                        "anti_flood_action": "timeout",
                        "anti_scam_action": "warn",
                        "anti_invite_action": "warn",
                        "anti_link_action": "warn",
                        "anti_ping_action": "warn",
                        "anti_alt_action": "warn",
                        "raid_action": "timeout",
                        "anti_nuke_action": "kick",
                    }
                    valid_actions = {"warn", "timeout", "kick", "ban"}
                    for key, default_action in action_settings.items():
                        if key not in request.form:
                            continue
                        selected_action = request.form.get(key, default_action).strip().lower()
                        if selected_action not in valid_actions:
                            abort(400, f"Ungültige Schutzaktion für {key}.")
                        cfg[key] = selected_action
                    timeout_settings = {
                        "anti_spam_timeout_minutes": 2,
                        "anti_flood_timeout_minutes": 2,
                        "anti_scam_timeout_minutes": 5,
                        "anti_invite_timeout_minutes": 5,
                        "anti_link_timeout_minutes": 5,
                        "anti_ping_timeout_minutes": 5,
                        "anti_alt_timeout_minutes": 5,
                        "raid_timeout_minutes": 10,
                        "anti_nuke_timeout_minutes": 5,
                    }
                    for key, default_minutes in timeout_settings.items():
                        if key not in request.form:
                            continue
                        try:
                            minutes = int(request.form.get(key, str(cfg.get(key, default_minutes))).strip())
                        except (TypeError, ValueError):
                            abort(400, f"{key}: Bitte eine ganze Zahl eingeben.")
                        if not 1 <= minutes <= 1440:
                            abort(400, f"{key} muss zwischen 1 und 1440 Minuten liegen.")
                        cfg[key] = minutes
                    for key, meta in NUMBER_SETTINGS.items():
                        if key not in request.form:
                            continue
                        raw = request.form.get(key, str(meta["default"])).strip()
                        try:
                            value = int(raw)
                        except (TypeError, ValueError):
                            abort(400, f"{meta['label']}: Bitte eine ganze Zahl eingeben.")
                        if not meta["min"] <= value <= meta["max"]:
                            abort(400, f"{meta['label']} muss zwischen {meta['min']} und {meta['max']} liegen.")
                        cfg[key] = value
                    from security_suite import guild_state as security_guild_state, save_guild_state as save_security_guild_state
                    secure_cfg = security_guild_state(guild.id)
                    secure_cfg["protection_logs_enabled"] = cfg.get("protection_logs_enabled", False)
                    secure_cfg["global_log_channel_id"] = cfg.get("protection_log_channel_id")
                    secure_cfg["alert_role_id"] = cfg.get("protection_alert_role_id")
                    secure_cfg["log_channels"] = {key: value for key, value in cfg.get("protection_log_channels", {}).items() if key in ("verification", "lockdown", "backup", "anti_alt", "anti_scam")}
                    if "secure_alt_alerts_enabled" in request.form:
                        secure_cfg["alt_alerts_enabled"] = request.form.get("secure_alt_alerts_enabled") == "on"
                    try:
                        alt_days = int(request.form.get("secure_alt_min_days", str(secure_cfg.get("alt_min_days", 7))).strip())
                    except (TypeError, ValueError):
                        abort(400, "Minimum account age must be a whole number.")
                    if not 1 <= alt_days <= 365:
                        abort(400, "Minimum account age must be between 1 and 365 days.")
                    if "secure_alt_min_days" in request.form:
                        secure_cfg["alt_min_days"] = alt_days
                    if "secure_scam_enabled" in request.form:
                        secure_cfg["scam_enabled"] = request.form.get("secure_scam_enabled") == "on"
                    for field, config_key in (("secure_log_channel", "log_channel_id"), ("secure_verify_channel", "verify_channel_id"), ("secure_verified_role", "verified_role_id"), ("secure_unverified_role", "unverified_role_id")):
                        if field in request.form:
                            secure_cfg[config_key] = int(request.form[field]) if request.form[field] else None
                    raw_domains = request.form.get("secure_blocked_domains") if "secure_blocked_domains" in request.form else None
                    domains = []
                    for domain in (raw_domains or "").splitlines():
                        domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
                        if domain and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain):
                            if domain not in domains:
                                domains.append(domain)
                    if len(domains) > 100:
                        abort(400, "Es können maximal 100 gesperrte Domains gespeichert werden.")
                    if raw_domains is not None:
                        secure_cfg["blocked_domains"] = domains
                    if any(key in request.form for key in ("secure_alt_alerts_enabled", "secure_alt_min_days", "secure_scam_enabled", "secure_log_channel", "secure_verify_channel", "secure_verified_role", "secure_unverified_role", "secure_blocked_domains", "protection_logs_enabled", "protection_log_channel_id", "protection_alert_role_id")) or any(key.startswith("protection_log_") for key in request.form):
                        save_security_guild_state(guild.id, secure_cfg)
                    whitelist_modules = (protection_module,) if protection_module else ("anti_spam", "anti_flood", "anti_scam", "anti_invite", "anti_link", "ping", "anti_alt", "anti_raid", "anti_nuke", "automod")
                    for module in whitelist_modules:
                        for kind, allowed_ids in (("role", role_ids), ("channel", channel_ids)):
                            field = f"protection_whitelist:{module}:{kind}s"
                            if protection_module and module == protection_module or not protection_module:
                                selected = request.form.getlist(field)
                            else:
                                continue
                            if any(value not in allowed_ids for value in selected):
                                abort(400, f"Ungültige Whitelist-Auswahl für {module}.")
                            cfg[f"protection_{module}_whitelist_{kind}_ids"] = sorted({int(value) for value in selected if value.isdigit()})
                if settings_section == "voice":
                    voice_ids = {str(item.id) for item in guild.voice_channels}
                    raw = request.form.get("tempvoice_trigger", "").strip()
                    if raw and raw not in voice_ids:
                        abort(400, "Ungültigen Sprachkanal ausgewählt.")
                    cfg["tempvoice_trigger"] = int(raw) if raw else None
                    raw = request.form.get("tempvoice_category", "").strip()
                    if raw and raw not in category_ids:
                        abort(400, "Ungültige Kategorie ausgewählt.")
                    cfg["tempvoice_category"] = int(raw) if raw else None
                if settings_section == "roles":
                    for key in ROLE_SETTINGS:
                        raw = request.form.get(key, "").strip()
                        if raw and raw not in role_ids:
                            abort(400, "Ungültige Rolle ausgewählt.")
                        cfg[key] = int(raw) if raw else None
                _save_json(data_path("config.json"), _config)
                changed_keys = sorted(key for key in set(original_cfg) | set(cfg) if original_cfg.get(key) != cfg.get(key))
                _audit_dashboard_change(guild.id, "Einstellungen: " + settings_section, session.get("user_id"), "Geänderte Felder: " + ", ".join(changed_keys))
            except Exception as exc:
                from werkzeug.exceptions import HTTPException
                if isinstance(exc, HTTPException):
                    raise
                cfg.clear()
                cfg.update(original_cfg)
                import traceback
                print(f"[DASHBOARD] Failed to save settings for guild {gid}: {type(exc).__name__}: {exc}", flush=True)
                traceback.print_exc()
                return _render("Speichern fehlgeschlagen", '<div class="card"><h1>Änderungen konnten nicht gespeichert werden</h1><p>Die Einstellungen wurden zurückgesetzt. Prüfe die Railway-Logs nach <code>[DASHBOARD] Failed to save settings</code>, um den genauen technischen Fehler zu sehen.</p><a class="button secondary" href="/guild/' + gid + '">Back to settings</a></div>', 500)
        else:
            abort(400, "Unbekannte Aktion.")
        return redirect(url_for("guild_page", guild_id=gid, section=settings_section if action == "settings" else "overview", module=request.form.get("protection_module", "") if action == "settings" else "", saved="1"))
    channels = _guild_channels(guild)
    roles = _guild_roles(guild)
    def options(items, current):
        out = ['<option value="">— Nicht festgelegt —</option>']
        for item_id, name in items:
            selected = " selected" if str(item_id) == str(current or "") else ""
            out.append(f'<option value="{item_id}"{selected}>{html.escape(name)}</option>')
        return "".join(out)
    section = request.args.get("section", "overview")
    settings_html = ""
    if section in ("general", "channels", "roles", "voice", "security", "timezone"):
        settings_html = '<section class="card" id="settings-panel"><h2>⚙️ ' + {"general":"General settings","channels":"Channels & logs","roles":"Roles","voice":"Temporary voice channels","security":"Protection & moderation","timezone":"Bot time zone"}[section] + '</h2><form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="settings"><input type="hidden" name="settings_section" value="' + section + '">'
        if section == "timezone":
            timezone_choices = ("UTC", "Europe/Vienna", "Europe/Berlin", "Europe/London", "Europe/Paris", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "Asia/Dubai", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney")
            selected_timezone = str(cfg.get("bot_timezone", "UTC"))
            settings_html += '<p class="muted">Lege fest, in welcher Zeitzone der Bot Zeiten für diesen Server anzeigen und verwenden soll. Diese Einstellung betrifft nur die Bot-Konfiguration.</p><label for="bot_timezone">Zeitzone</label><select id="bot_timezone" name="bot_timezone">'
            settings_html += ''.join('<option value="' + zone + '"' + (' selected' if selected_timezone == zone else '') + '>' + zone.replace("_", " ") + '</option>' for zone in timezone_choices)
            settings_html += '</select><div class="notice">Aktuelle Bot-Zeit: <strong>' + html.escape(datetime.now(ZoneInfo(selected_timezone if selected_timezone in timezone_choices else "UTC")).strftime("%d.%m.%Y · %H:%M")) + '</strong></div>'
            selected_bot_language = str(cfg.get("bot_language", "auto")).lower()
            if selected_bot_language not in {"auto", "en", "de"}:
                selected_bot_language = "auto"
            settings_html += '<h3>🌐 Bot language</h3><p class="muted">Choose the language used for bot messages on this server. This is the same setting as in General settings.</p><label for="bot_language">Language</label><select id="bot_language" name="bot_language">'
            for language_value, language_label in (("auto", "Automatic (Discord server language)"), ("en", "English"), ("de", "Deutsch")):
                selected = " selected" if selected_bot_language == language_value else ""
                settings_html += f'<option value="{language_value}"{selected}>{language_label}</option>'
            settings_html += '</select>'
        elif section == "general":
            bot_enabled_checked = " checked" if cfg.get("bot_enabled", True) else ""
            settings_html += '<div class="check"><input type="checkbox" id="bot_enabled" name="bot_enabled"' + bot_enabled_checked + '><label for="bot_enabled">🐺 Enable IronWolf on this server</label></div><p class="muted">When disabled, the bot will not respond on this server. New servers start disabled; existing servers keep their current behavior.</p>'
            selected_bot_language = str(cfg.get("bot_language", "auto")).lower()
            if selected_bot_language not in {"auto", "en", "de"}:
                selected_bot_language = "auto"
            settings_html += '<h3>🌐 Bot language</h3><p class="muted">Choose the language used for bot replies, embeds, buttons, menus, and other bot-generated text. Automatic follows this Discord server preferred language (English fallback).</p><label for="bot_language">Language</label><select id="bot_language" name="bot_language">'
            for language_value, language_label in (("auto", "Automatic (Discord server language)"), ("en", "English"), ("de", "Deutsch")):
                selected = " selected" if selected_bot_language == language_value else ""
                settings_html += f'<option value="{language_value}"{selected}>{language_label}</option>'
            settings_html += '</select>'
            settings_html += '<h3>👋 Welcome module · Channels</h3><p class="muted">Choose where IronWolf welcomes new members and where goodbye messages are posted.</p>'
            settings_html += '<label for="welcome_channel">Public welcome channel</label><select id="welcome_channel" name="welcome_channel">' + options(channels, cfg.get("welcome_channel")) + '</select>'
            settings_html += '<label for="goodbye_channel">Goodbye channel</label><select id="goodbye_channel" name="goodbye_channel">' + options(channels, cfg.get("goodbye_channel")) + '</select>'
            for key, label in TEXT_SETTINGS.items():
                settings_html += f'<label for="{key}">{label["label"]}</label><small>{label["help"]}</small><textarea id="{key}" name="{key}" maxlength="{label["max_length"]}">{html.escape(str(cfg.get(key, "")))}</textarea>'
            for key in ("welcome_bots_enabled", "welcome_dm_enabled", "welcome_embed", "leave_enabled", "leave_embed"):
                label = {"welcome_embed": "Send welcome message as an embed", "leave_enabled": "Enable goodbye messages", "leave_embed": "Send goodbye message as an embed"}.get(key, BOOL_SETTINGS.get(key, key))
                checked = " checked" if cfg.get(key, False) else ""
                settings_html += f'<div class="check" id="protection-{key}"><input type="checkbox" id="{key}" name="{key}"{checked}><label for="{key}">{html.escape(label)}</label></div>'

            checked = " checked" if cfg.get("invite_tracker_enabled", False) else ""
            settings_html += f'<div class="check"><input type="checkbox" id="invite_tracker_enabled" name="invite_tracker_enabled"{checked}><label for="invite_tracker_enabled">{html.escape(BOOL_SETTINGS["invite_tracker_enabled"])}</label></div>'
        if section == "channels":
            for key, label in CHANNEL_SETTINGS.items():
                if key in {"birthday_channel", "verify_channel", "registration_channel", "suggestion_channel", "ticket_category", "welcome_channel", "goodbye_channel", "invite_log_channel", "security_log_channel", "analytics_log_channel", "ticket_log_channel", "activity_log_channel", "log_channel_id"}:
                    continue
                settings_html += f'<label for="{key}">{html.escape(label)}</label><select id="{key}" name="{key}">{options(channels, cfg.get(key))}</select>'
        if section == "roles":
            for key, label in ROLE_SETTINGS.items():
                settings_html += f'<label for="{key}">{html.escape(label)}</label><select id="{key}" name="{key}">{options(roles, cfg.get(key))}</select>'
            if request.args.get("role_created") == "1":
                settings_html += '<div class="notice">✅ Discord-Rolle erstellt. Du kannst sie jetzt im Nachrichten-Editor für einen Rollen-Button auswählen.</div>'
        if section == "voice":
            voice_options = options([(channel.id, channel.name) for channel in guild.voice_channels], cfg.get("tempvoice_trigger"))
            category_options = options([(category.id, category.name) for category in guild.categories], cfg.get("tempvoice_category"))
            settings_html += '<p class="muted">Wähle den Sprachkanal, über den Nutzer temporäre Räume erstellen, und die Zielkategorie.</p>'
            settings_html += f'<label for="tempvoice_trigger">{VOICE_CHANNEL_SETTINGS["tempvoice_trigger"]}</label><select id="tempvoice_trigger" name="tempvoice_trigger">{voice_options}</select>'
            settings_html += f'<label for="tempvoice_category">{CATEGORY_SETTINGS["tempvoice_category"]}</label><select id="tempvoice_category" name="tempvoice_category">{category_options}</select>'
        if section == "security":
            protection_module = request.args.get("module", "").strip()
            if protection_module not in {"automod", "anti_scam", "anti_invite", "anti_link", "ping", "anti_alt", "anti_raid", "anti_nuke", "security_log"}:
                protection_module = ""
            if protection_module == "security_log":
                logs_enabled = " checked" if cfg.get("protection_logs_enabled", False) else ""
                settings_html += '<h3>📋 Security Log</h3><p class="muted">Choose where security events should be sent. The shared channel receives events from every enabled protection system. You can optionally override the destination for individual systems below.</p>'
                settings_html += '<div class="check"><input type="checkbox" id="protection_logs_enabled" name="protection_logs_enabled"' + logs_enabled + '><label for="protection_logs_enabled">Enable Security Logs</label></div>'
                settings_html += '<section class="protection-group"><h4>📥 One channel for all security logs</h4><p class="muted">Select one channel to collect every security event in the same place. Leave individual destinations empty to keep all events here.</p>'
                settings_html += '<label for="protection_log_channel_id">Shared security log channel</label><select id="protection_log_channel_id" name="protection_log_channel_id">' + options(channels, cfg.get("protection_log_channel_id")) + '</select></section>'
                settings_html += '<section class="protection-group"><h4>🎯 Individual channel overrides</h4><p class="muted">Optional: choose a different channel for a specific protection system. Leave it unselected to use the shared channel above.</p><div class="protection-grid">'
                settings_html += '<article class="protection-card"><label for="protection_alert_role_id">Alert role to ping (optional)</label><select id="protection_alert_role_id" name="protection_alert_role_id">' + options(roles, cfg.get("protection_alert_role_id")) + '</select></article>'
                log_labels = [("automod","Spam & Flood Protection"),("anti_scam","Anti-Scam"),("anti_invite","Anti-Invite"),("anti_link","Anti-Link / Webhook"),("ping","Ping Protection"),("anti_alt","Anti-Alt / New Accounts"),("anti_raid","Anti-Raid"),("anti_nuke","Anti-Nuke")]
                for log_system, log_label in log_labels:
                    current_log = cfg.get("protection_log_channels", {}).get(log_system)
                    settings_html += f'<article class="protection-card"><label for="protection_log_{log_system}">{log_label}</label><select id="protection_log_{log_system}" name="protection_log_{log_system}">{options(channels, current_log)}</select></article>'
                settings_html += '</div></section>'
            if protection_module:
                settings_html += '<input type="hidden" name="protection_module" value="' + protection_module + '">'
                settings_html += '<p class="muted">Du bearbeitest ausschließlich dieses Schutzmodul. AutoMod, Anti-Spam und Anti-Flood sind hier zu einem gemeinsamen Modul zusammengefasst.</p>'
            if protection_module == "automod":
                settings_html += '<h3>🛡️ Spam & Flood Protection</h3><p class="muted">Ein gemeinsames Schutzmodul: AutoMod, Anti-Spam und Anti-Flood arbeiten zusammen und werden über einen einzigen Schalter gesteuert.</p>'
                checked = " checked" if cfg.get("automod_enabled", False) else ""
                settings_html += f'<div class="check"><input type="checkbox" id="automod_enabled" name="automod_enabled"{checked}><label for="automod_enabled">AutoMod aktivieren</label></div>'
                for key, label, minimum, maximum, default in (("automod_threshold", "Nachrichten bis zur Spam-Erkennung", 3, 20, 6), ("automod_window_seconds", "Erkennungszeitraum (Sekunden)", 3, 30, 8), ("automod_timeout_minutes", "Timeout-Dauer (Minuten)", 1, 60, 2)):
                    value = max(minimum, min(maximum, int(cfg.get(key, default) or default)))
                    settings_html += f'<label for="{key}">{label}</label><input id="{key}" name="{key}" type="number" min="{minimum}" max="{maximum}" value="{value}" required>'
                settings_html += '<h4>Gemeinsame Schutz-Ausnahmen</h4>'
                settings_html += _whitelist_picker("protection_whitelist:automod:roles", roles, cfg.get("protection_automod_whitelist_role_ids", []), "Ausgenommene Rollen", "wl-automod-roles")
                settings_html += _whitelist_picker("protection_whitelist:automod:channels", channels, cfg.get("protection_automod_whitelist_channel_ids", []), "Ausgenommene Kanäle", "wl-automod-channels")
            if protection_module == "anti_invite":
                checked = " checked" if cfg.get("invite_link_protection_enabled", False) else ""
                settings_html += '<h3>🔗 Anti-Invite</h3><div class="check"><input type="checkbox" id="invite_link_protection_enabled" name="invite_link_protection_enabled"' + checked + '><label for="invite_link_protection_enabled">Discord-Einladungslinks erkennen und blockieren</label></div>'
            if protection_module == "anti_scam":
                checked = " checked" if cfg.get("scam_link_protection_enabled", False) else ""
                settings_html += '<h3>🎣 Anti-Scam</h3><div class="check"><input type="checkbox" id="scam_link_protection_enabled" name="scam_link_protection_enabled"' + checked + '><label for="scam_link_protection_enabled">Scam-Links und verdächtige Domains erkennen</label></div>'
                settings_html += '<label for="link_blocked_domains">Gesperrte Domains (eine pro Zeile)</label><small>Zum Beispiel: example.invalid · Maximal 100 Domains</small><textarea id="link_blocked_domains" name="link_blocked_domains" maxlength="10000">' + html.escape("\n".join(cfg.get("link_blocked_domains", []) or [])) + '</textarea>'
            if protection_module == "anti_link":
                checked = " checked" if cfg.get("link_protection_enabled", False) else ""
                settings_html += '<h3>🧱 Anti-Link</h3><div class="check"><input type="checkbox" id="link_protection_enabled" name="link_protection_enabled"' + checked + '><label for="link_protection_enabled">Link-Schutz aktivieren</label></div>'
                checked = " checked" if cfg.get("webhook_link_protection_enabled", False) else ""
                settings_html += '<div class="check"><input type="checkbox" id="webhook_link_protection_enabled" name="webhook_link_protection_enabled"' + checked + '><label for="webhook_link_protection_enabled">Links in Webhook-Nachrichten erkennen</label></div>'
            if protection_module != "automod":
                settings_html += (
                    '<div class="notice" style="margin-bottom:18px"><strong>One control panel for your server protection.</strong> '
                    'Enable the protections you need, choose one response per system, and set a timeout only when Timeout is selected. '
                    'All settings are saved for this Discord server.</div>'
                    '<style>'
                    '.protection-group{margin:18px 0;padding:16px;border:1px solid var(--border);border-radius:16px;background:rgba(127,127,127,.035)}'
                    '.protection-group h3{margin:0 0 6px}.protection-group>p{margin:0 0 14px}'
                    '.protection-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(245px,1fr));gap:12px}'
                    '.protection-card{padding:14px;border:1px solid var(--border);border-radius:12px;background:rgba(127,127,127,.045);min-width:0}'
                    '.protection-card h4{margin:0 0 5px;font-size:15px}.protection-card p{font-size:12px;color:var(--muted);margin:0 0 12px;min-height:32px}'
                    '.protection-card label{display:block;font-size:12px;font-weight:700;margin:8px 0 5px}'
                    '.protection-card select,.protection-card input[type=number]{width:100%;box-sizing:border-box}'
                    '.protection-timeout[hidden]{display:none}'
                    '</style>'
                )
                for key in ("anti_nuke_enabled", "anti_raid_enabled"):
                    if protection_module and key != ("anti_nuke_enabled" if protection_module == "anti_nuke" else "anti_raid_enabled"):
                        continue
                    if protection_module and protection_module not in {"anti_nuke", "anti_raid"}:
                        continue
                    label = BOOL_SETTINGS[key]
                    checked = " checked" if cfg.get(key, False) else ""
                    settings_html += f'<div class="check"><input type="checkbox" id="{key}" name="{key}"{checked}><label for="{key}">{html.escape(label)}</label></div>'
                protection_groups = [
                    ("💬 Message protection", "Detects disruptive message patterns and suspicious content.", [
                        ("anti_spam_action", "Anti-Spam", "Detects repeated or unsolicited messages.", "timeout", "anti_spam_timeout_minutes", 2),
                        ("anti_flood_action", "Anti-Flood", "Detects rapid message bursts in a short period.", "timeout", "anti_flood_timeout_minutes", 2),
                        ("anti_scam_action", "Anti-Scam", "Detects suspicious scam content and malicious links.", "warn", "anti_scam_timeout_minutes", 5),
                    ]),
                    ("🔗 Link & invite protection", "Control how suspicious links and unauthorized invites are handled.", [
                        ("anti_invite_action", "Anti-Invite", "Detects Discord invite links that are not allowed.", "warn", "anti_invite_timeout_minutes", 5),
                        ("anti_link_action", "Anti-Link / Webhook", "Checks links posted by members and webhooks.", "warn", "anti_link_timeout_minutes", 5),
                    ]),
                    ("🛡️ Member & server protection", "Protect members, roles, and the server during suspicious activity.", [
                        ("anti_ping_action", "Ping Protection", "Detects mentions of protected users or roles.", "warn", "anti_ping_timeout_minutes", 5),
                        ("anti_alt_action", "Anti-Alt", "Responds to newly created accounts based on your configured checks.", "warn", "anti_alt_timeout_minutes", 5),
                        ("raid_action", "Anti-Raid", "Responds to bursts of new members during a raid event.", "timeout", "raid_timeout_minutes", 10),
                        ("anti_nuke_action", "Anti-Nuke", "Responds to suspicious destructive server actions.", "kick", "anti_nuke_timeout_minutes", 5),
                    ]),
                ]
                for group_title, group_help, systems in protection_groups:
                    if protection_module:
                        systems = [item for item in systems if {"anti_spam_action":"anti_spam","anti_flood_action":"anti_flood","anti_scam_action":"anti_scam","anti_invite_action":"anti_invite","anti_link_action":"anti_link","anti_ping_action":"ping","anti_alt_action":"anti_alt","raid_action":"anti_raid","anti_nuke_action":"anti_nuke"}.get(item[0]) == protection_module]
                        if not systems:
                            continue
                    settings_html += f'<section class="protection-group"><h3>{group_title}</h3><p class="muted">{group_help}</p><div class="protection-grid">'
                    for key, label, description, default_action, timeout_key, default_minutes in systems:
                        selected_action = str(cfg.get(key, default_action)).lower()
                        if selected_action not in {"warn", "timeout", "kick", "ban"}:
                            selected_action = default_action
                        try:
                            minutes = max(1, min(1440, int(cfg.get(timeout_key, default_minutes) or default_minutes)))
                        except (TypeError, ValueError):
                            minutes = default_minutes
                        settings_html += (
                            f'<article class="protection-card" id="protection-{key}"><h4>{label}</h4><p>{description}</p>'
                            f'<label for="{key}">When detected</label><select class="protection-action" id="{key}" name="{key}" data-timeout="{timeout_key}">'
                        )
                        for action_value, action_label in (("warn", "Warn"), ("timeout", "Timeout"), ("kick", "Kick"), ("ban", "Ban")):
                            selected = " selected" if selected_action == action_value else ""
                            settings_html += f'<option value="{action_value}"{selected}>{action_label}</option>'
                        timeout_hidden = "" if selected_action == "timeout" else " hidden"
                        settings_html += (
                            f'</select><div class="protection-timeout"{timeout_hidden}>'
                            f'<label for="{timeout_key}">Timeout duration (minutes)</label>'
                            f'<input id="{timeout_key}" name="{timeout_key}" type="number" min="1" max="1440" value="{minutes}" required>'
                            '</div>'
                        )
                        threshold_key = {"raid_action": "raid_threshold", "anti_nuke_action": "anti_nuke_threshold"}.get(key)
                        if threshold_key:
                            threshold_meta = NUMBER_SETTINGS[threshold_key]
                            threshold_value = max(threshold_meta["min"], min(threshold_meta["max"], int(cfg.get(threshold_key, threshold_meta["default"]) or threshold_meta["default"])))
                            settings_html += f'<label for="{threshold_key}">{html.escape(threshold_meta["label"])}</label><input id="{threshold_key}" name="{threshold_key}" type="number" min="{threshold_meta["min"]}" max="{threshold_meta["max"]}" value="{threshold_value}" required><small>{html.escape(threshold_meta["help"])}</small>'
                        whitelist_slug = {"raid_action": "anti_raid", "anti_ping_action": "ping"}.get(key, key.removesuffix("_action"))
                        settings_html += '<h5>Whitelist – nur ' + label + '</h5>'
                        settings_html += _whitelist_picker("protection_whitelist:" + whitelist_slug + ":roles", roles, cfg.get(f"protection_{whitelist_slug}_whitelist_role_ids", []), "Ausgenommene Rollen", "wl-" + whitelist_slug + "-roles")
                        settings_html += _whitelist_picker("protection_whitelist:" + whitelist_slug + ":channels", channels, cfg.get(f"protection_{whitelist_slug}_whitelist_channel_ids", []), "Ausgenommene Kanäle", "wl-" + whitelist_slug + "-channels")
                        settings_html += '</article>'
                    settings_html += '</div></section>'
                settings_html += (
                    '<script>'
                    'document.querySelectorAll(".protection-action").forEach(select=>{'
                    'const update=()=>{const box=select.parentElement.querySelector(".protection-timeout");'
                    'if(box){box.hidden=select.value!=="timeout";}};'
                    'select.addEventListener("change",update);update();});'
                    '</script>'
                )
                if not protection_module or protection_module == "anti_alt":
                    from security_suite import guild_state as security_guild_state
                    secure_cfg = security_guild_state(guild.id)
                    settings_html += '<section class="protection-group"><h3>⚙️ Advanced security settings</h3><p class="muted">Additional checks, verification roles, logging, and custom blocked domains.</p>'
                    if not protection_module or protection_module == "anti_alt":
                        key = "secure_alt_alerts_enabled"
                        checked = " checked" if secure_cfg.get("alt_alerts_enabled", False) else ""
                        settings_html += f'<div class="check"><input type="checkbox" id="{key}" name="{key}"{checked}><label for="{key}">Enable alerts for very new accounts</label></div>'
                        alt_days = max(1, min(365, int(secure_cfg.get("alt_min_days", 7) or 7)))
                        settings_html += f'<label for="secure_alt_min_days">Minimum account age for alerts (days)</label><input id="secure_alt_min_days" name="secure_alt_min_days" type="number" min="1" max="365" value="{alt_days}" required>'

                    if not protection_module:
                        settings_html += '<label for="secure_verify_channel">Verification channel (Secure Verify)</label><select id="secure_verify_channel" name="secure_verify_channel">' + options(channels, secure_cfg.get("verify_channel_id")) + '</select>'
                        settings_html += '<label for="secure_verified_role">Verified role</label><select id="secure_verified_role" name="secure_verified_role">' + options(roles, secure_cfg.get("verified_role_id")) + '</select>'
                        settings_html += '<label for="secure_unverified_role">Unverified role</label><select id="secure_unverified_role" name="secure_unverified_role">' + options(roles, secure_cfg.get("unverified_role_id")) + '</select>'

                    settings_html += '</section>'

        if request.args.get("saved") == "1":
            settings_html += '<div class="notice">✅ Changes saved successfully.</div>'
        settings_html += '<div style="display:flex;justify-content:flex-end;margin-top:18px"><button type="submit">💾 Save changes</button></div>'
        settings_html += '</form></section>'
        if section == "channels":
            log_path = data_path("server_logs.json")
            try:
                log_db = json.loads(log_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                log_db = {}
            log_cfg = log_db.get(gid, {})
            log_enabled = " checked" if log_cfg.get("enabled", False) else ""
            all_in_one = bool(log_cfg.get("all_in_one", True))
            all_in_one_checked = " checked" if all_in_one else ""
            log_channel = options(channels, log_cfg.get("channel_id"))
            saved_log_channels = log_cfg.get("channels") if isinstance(log_cfg.get("channels"), dict) else {}
            category_defs = [
                ("messages", "💬 Nachrichten", "Nachrichten bearbeitet/gelöscht, Reaktionen und Pins"),
                ("members", "👥 Mitglieder", "Beitritte, Austritte, Kicks, Bans, Nicknames, Timeouts und Rollen"),
                ("roles", "🎭 Rollen", "Rollen erstellt, gelöscht und geändert"),
                ("channels", "📁 Kanäle", "Kanäle erstellt, gelöscht, umbenannt und Berechtigungen"),
                ("voice", "🔊 Voice & Stage", "Voice-Beitritte, Wechsel, Verlassen und Statusänderungen"),
                ("invites", "🔗 Einladungen", "Einladungen erstellt und gelöscht"),
                ("emojis", "😀 Emojis & Sticker", "Emojis und Sticker erstellt, gelöscht und geändert"),
                ("threads", "🧵 Threads", "Threads erstellt, gelöscht und aktualisiert"),
                ("webhooks", "🪝 Webhooks", "Webhook-Konfiguration geändert"),
                ("integrations", "⚙️ Integrationen & Events", "Integrationen, AutoMod-Regeln und geplante Events"),
                ("server", "🏠 Server", "Servereinstellungen und sonstige Serverereignisse"),
            ]
            saved_categories = log_cfg.get("categories") if isinstance(log_cfg.get("categories"), dict) else {}
            category_html = ""
            for key, label, description in category_defs:
                checked = " checked" if saved_categories.get(key, True) else ""
                selected_log_channel = saved_log_channels.get(key)
                category_channel_options = options(channels, selected_log_channel)
                category_html += (
                    '<details class="protection-group" style="margin-top:9px"><summary style="cursor:pointer;font-weight:700">'
                    + html.escape(label) + '</summary><p class="muted">' + html.escape(description) + '</p>'
                    + '<div class="check"><input type="checkbox" id="log-category-' + key + '" name="log_category:' + key + '"' + checked + '>'
                    + '<label for="log-category-' + key + '">Diese Kategorie protokollieren</label></div>'
                    + '<label for="log-channel-' + key + '">Log-Kanal für diese Kategorie</label>'
                    + '<select id="log-channel-' + key + '" name="log_channel:' + key + '">' + category_channel_options + '</select></details>'
                )
            settings_html += (
                '<section class="card" id="logging-settings" style="margin-top:22px">'
                '<span class="pill">SERVER ACTIVITY</span>'
                '<h2>📋 Discord-Logs</h2>'
                '<p class="muted">Öffne eine Kategorie, um sie einzeln ein- oder auszuschalten. Ausgeschaltete Kategorien erzeugen keine Einträge. Ticket-Nachrichten werden aus Datenschutzgründen nicht mitgeloggt.</p>'
                '<form method="post">' + _csrf_field() +
                '<input type="hidden" name="action" value="server_logs_simple">'
                '<div class="check"><input type="checkbox" id="server-logs-enabled-simple" name="enabled"' + log_enabled + '>'
                '<label for="server-logs-enabled-simple">Gesamtes Log-System aktivieren</label></div>'
                '<div class="check"><input type="checkbox" id="server-logs-all-in-one" name="all_in_one"' + all_in_one_checked + '>'
                '<label for="server-logs-all-in-one">Alle Log-Kategorien in einem Kanal sammeln</label></div>'
                '<div id="server-logs-common-channel" style="' + ('display:block' if all_in_one else 'display:none') + '">'
                '<label for="server-logs-channel-simple">Gemeinsamer Log-Kanal</label>'
                '<select id="server-logs-channel-simple" name="channel_id">' + log_channel + '</select></div>'
                '<h3 style="margin-top:18px">Log-Kategorien</h3>' + category_html +
                '<script>const allLogs=document.getElementById("server-logs-all-in-one");const commonLog=document.getElementById("server-logs-common-channel");if(allLogs&&commonLog){allLogs.addEventListener("change",()=>{commonLog.style.display=allLogs.checked?"block":"none";});}</script>'
                '<button type="submit" style="margin-top:16px">💾 Log-Einstellungen speichern</button></form></section>'
            )
            if request.args.get("saved") == "1":
                settings_html += '<div class="notice">✅ Log-Einstellungen gespeichert.</div>'
            notruf_saved = cfg.get("notruf_hamburg") if isinstance(cfg.get("notruf_hamburg"), dict) else {}
            notruf_channel_options = options(channels, notruf_saved.get("channel_id"))
            notruf_status = '<div class="notice">✅ Ein Discord-Webhook ist gespeichert.</div>' if notruf_saved.get("webhook_url") else '<p class="muted">Noch kein Webhook hinterlegt.</p>'
            saved_notice = {"notruf_saved": "✅ Notruf-Hamburg-Webhook und Zielkanal gespeichert.", "notruf_test": "✅ Testnachricht wurde über den Webhook gesendet.", "notruf_removed": "✅ Notruf-Hamburg-Webhook entfernt."}.get(request.args.get("saved"), "")
            settings_html += (
                '<section class="card" id="notruf-hamburg" style="margin-top:22px">'
                '<span class="pill">NOTRUF HAMBURG</span><h2>🚨 Notruf Hamburg · Discord-Webhook</h2>'
                '<p class="muted">Füge den Discord-Webhook ein, den du beim Kauf des Notruf-Hamburg-Pakets erhalten hast, und wähle den zugehörigen Zielkanal. Discord-Webhooks sind fest an einen Kanal gebunden; der ausgewählte Kanal muss deshalb zum Webhook passen.</p>'
                + notruf_status + (('<div class="notice">' + saved_notice + '</div>') if saved_notice else '') +
                '<form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="notruf_hamburg_save">'
                '<label for="notruf_webhook_url">Notruf-Hamburg-Webhook-URL</label>'
                '<input id="notruf_webhook_url" name="notruf_webhook_url" type="password" autocomplete="new-password" placeholder="' + ('Gespeicherter Webhook bleibt unverändert, wenn das Feld leer bleibt' if notruf_saved.get("webhook_url") else 'https://discord.com/api/webhooks/...') + '">'
                '<label for="notruf_channel_id">Discord-Zielkanal</label><select id="notruf_channel_id" name="notruf_channel_id" required>' + notruf_channel_options + '</select>'
                '<div class="check"><input type="checkbox" id="remove_notruf_webhook" name="remove_notruf_webhook"><label for="remove_notruf_webhook">Gespeicherten Webhook entfernen</label></div>'
                '<button type="submit">💾 Notruf-Einstellungen speichern</button></form>'
                + ('<form method="post" style="margin-top:10px">' + _csrf_field() + '<input type="hidden" name="action" value="notruf_hamburg_test"><button class="secondary" type="submit">🧪 Testnachricht senden</button></form>' if notruf_saved.get("webhook_url") else '')
                + '<p class="muted">Die Webhook-URL wird vertraulich gespeichert und auf der Website nicht wieder angezeigt. Der Test prüft die Verbindung und sendet eine Testnachricht.</p></section>'
            )
        if section == "roles":
            settings_html += '<section class="card"><h3>＋ Create Discord role</h3><p class="muted">Creates a Discord role on your server. You can then select it as a role button in the Message Builder.</p><form method="post" action="/guild/' + gid + '/roles/create">' + _csrf_field() + '<label for="role_name">Role name</label><input id="role_name" name="role_name" maxlength="100" required placeholder="z. B. Gaming, Ankündigungen oder Verifiziert"><label for="role_color">Role color</label><input id="role_color" name="role_color" type="color" value="#5865F2" style="height:48px;padding:5px"><button type="submit">🎭 Create Discord role</button></form></section>'
    module_records = _module_records(guild.id)
    modules_html = '<section class="card" id="modules"><h2>🧩 Enable/disable modules</h2><p class="muted">Applies only to this server. A disabled module blocks its commands; other servers remain unchanged.</p><form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="modules">'
    for item in module_records:
        checked = " checked" if item["enabled"] else ""
        modules_html += f'<div class="row"><strong>{html.escape(item["name"])}</strong><div class="check"><input type="checkbox" id="module-{html.escape(item["name"])}" name="module:{html.escape(item["name"])}"{checked}><label for="module-{html.escape(item["name"])}">Enabled</label></div></div>'
    if not module_records:
        modules_html += '<p class="muted">No modules are currently registered.</p>'
    modules_html += '<button type="submit">Save modules</button></form></section>'
    module_form = '<section class="card" id="module-template"><h2>🛠️ Create module template</h2><p class="muted">Creates a downloadable, safe discord.py cog template. The file is not loaded automatically.</p><form method="post" action="/create-module">' + _csrf_field() + f'<input type="hidden" name="guild_id" value="{gid}"><label for="module_name">Module name</label><input id="module_name" name="module_name" type="text" required maxlength="40" pattern="[A-Za-z][A-Za-z0-9_]*" placeholder="mein_modul"><label for="description">Description</label><input id="description" name="description" type="text" maxlength="120" placeholder="What does this module do?"><label for="command_name">Example command</label><input id="command_name" name="command_name" type="text" maxlength="32" pattern="[a-z][a-z0-9-]*" value="mein-modul" required><button type="submit">Create template</button></form></section>'
    section_links = [
        ("general", "⚙️ Welcome & General", "General server settings"),
        ("channels", "📡 Channels & Logs", "Configure logging, tickets, suggestions, and verification channels"),
        ("roles", "🎭 Roles", "Configure support and security roles"),
        ("voice", "🔊 Temporary Voice Channels", "Trigger und Zielkategorie für temporäre Räume"),
    ]
    settings_cards = ''.join('<a class="card dashboard-card" href="/guild/' + gid + '?section=' + key + '"><h2>' + title + '</h2><p>' + desc + '</p><span class="card-link">Open settings →</span></a>' for key, title, desc in section_links)
    if section != "overview" and section not in {"general", "channels", "roles", "voice", "security", "timezone", "modules", "template"}:
        section = "overview"
    popular = [
        ("👋", "Welcome & Goodbye", "Welcome messages and private DMs", "/welcome"),
        ("🎟️", "Support Tickets", "Ticket panels and support teams", "/tickets"),
        ("🔐", "Verification", "Member verification and roles", "/verification"),
        ("✉️", "Messages & Buttons", "Create embeds and interactive buttons", "/messages"),
        ("🎭", "Reaction Roles", "Self-service member roles", "/reaction-roles"),
        ("🛡️", "Security Center", "Anti-raid and server protection", "?section=security#settings-panel"),
        ("🧪", "Security Lab", "Safely simulate raid, nuke and malicious-link attacks with no real server changes", "/security-lab"),
    ]
    categories = [
        ("👥 Community & Team", [
            ("👋", "Welcome & Goodbye", "Welcome messages, goodbye messages and DMs", "/welcome"),
            ("🎂", "Birthdays", "Birthday announcements and saved dates", "/birthdays"),
            ("👥", "Team Management", "Manage team members and staff workflows", "/team-management"),
            ("📅", "Absence Management", "Track team absences and availability", "/absence-management"),
            ("📋", "Team List", "Publish your server team", "/teamlist"),
            ("💬", "Anonymous Feedback", "Collect suggestions and feedback", "/feedback"),
            ("📝", "Applications", "Manage member and staff applications", "/applications"),
            ("🎟️", "Support Tickets", "Ticket panels and support teams", "/tickets"),
            ("🆘", "Quick Support", "Automatic support-team pings in tickets", "/quick-support"),
            ("📨", "Invite Tracker (Free)", "Track member invitations and rewards", "?section=general#settings-panel"),
        ]),
        ("🎭 Roles & Member Access", [
            ("🎭", "AutoRole", "Assign roles automatically to new members", "/auto-role"),
            ("🏷️", "AutoNickname", "Manage automatic member nicknames", "/auto-nickname"),
            ("🔁", "Reaction Roles", "Self-service roles through reactions", "/reaction-roles"),
            ("🎖️", "Roles & Rewards", "Configure support and reward roles", "?section=roles#settings-panel"),
            ("🔐", "Verification", "Verification panels, channels and roles", "/verification"),
        ]),
        ("🛡️ Security & Moderation", [
            ("🛡️", "Security Center", "Alle Sicherheitsfunktionen zentral verwalten", "/security-center"),
            ("⚔️", "Action Center", "Moderation and server actions", "/actions"),
        ]),
        ("⚙️ Server Setup & Customization", [
            ("🌐", "Bot Time Zone", "Set the server bot time zone", "?section=timezone"),
            ("📡", "Channels & Logs", "Configure logs and destination channels", "?section=channels#settings-panel"),
            ("✉️", "Message Builder", "Create messages, embeds and interactive buttons", "/messages"),
            ("🎭", "RP Start / Stop", "Control roleplay sessions", "/rp-control"),
            ("🔊", "Temporary Voice", "Voice triggers and room categories", "/temporary-voice"),
            ("🪪", "RP ID Card", "Customize the questions and labels printed on RP ID cards", "/ausweis"),
            ("🎨", "Server Branding", "Customize the server dashboard branding", "/branding"),
            ("🤖", "Custom Bot Profile", "Configure a custom bot identity", "/custom-bot"),
        ]),
        ("📈 Automation & Progress", [
            ("📣", "Automation", "Automate recurring server workflows", "/automation"),
            ("💰", "Economy", "Economy and shop features", "/economy"),
            ("🚀", "Server Boosts", "Configure server boost rewards", "/server-boost"),
            ("⏱️", "Shift Management", "Track staff shifts", "/shifts"),
        ]),
        ("🤖 AI & Creativity", [
            ("🧠", "AI Assistant", "Configure the server knowledge assistant and its dedicated response channel", "/ai"),
        ]),
        ("🎮 Gaming & Community Fun", [
            ("🎮", "IronWolf Games", "Launch interactive server games", "/games"),
            ("🧩", "Mini-Games", "Counting, quizzes, hangman and more", "/mini-games"),
            ("🎮", "Gaming Verification", "Connect supported gaming accounts", "/verified-accounts"),
        ]),
        ("📊 Analytics & System", [
            ("📊", "Server Statistics", "Live counters in voice channels", "/server-statistics"),
            ("📈", "Live Statistics", "Activity and command usage", "/stats"),
            ("⌘", "Commands", "Enable or disable Discord commands", "/commands"),
            ("⌘", "Command Log", "Configure command activity logging", "/command-log"),
            ("📜", "Audit Log", "Review dashboard changes", "/audit-log"),
            ("🩺", "System Health", "Bot connection and permissions", "/health"),
            ("🗄️", "Backup & Restore", "Export and restore server settings", "/backup"),
            ("🧩", "Module Manager", "Enable or disable bot modules", "?section=modules"),
            ("🛠️", "Module Templates", "Create a downloadable module starter", "?section=template"),
        ]),
        ("👑 Premium Modules", [
            ("✨", "Premium Overview", "View premium features and availability", "/premium"),
            ("📊", "WolfAnalytics", "Advanced server analytics", "/wolfanalytics"),
        ]),
    ]
    def module_cards(items, popular_style=False):
        css_class = "iw-popular-card" if popular_style else "iw-module-card"
        cards = []
        for icon, title, description, suffix in items:
            premium_feature_by_suffix = {
                "/ai": "ticket", "/tickets": "ticket", "/branding": "branding",
                "/custom-bot": "custom_bot",
                "/automation": "automation", "/applications": "applications",
                "/wolfanalytics": "wolfanalytics",
            }
            premium_feature = premium_feature_by_suffix.get(suffix)
            locked = bool(premium_feature and not guild_has_feature(cfg, premium_feature))
            premium_note = '<em>🔒 Premium erforderlich</em>' if locked else ('<em>👑 Premium enthalten</em>' if premium_feature else '')
            destination = "/guild/" + gid + ("/premium" if locked else suffix)
            cards.append(
                '<a class="' + css_class + (' premium-locked' if locked else '') +
                '" style="' + ('opacity:.55;filter:grayscale(1)' if locked else '') +
                '" href="' + destination + '"><span class="iw-icon">' + icon +
                '</span><span><strong>' + html.escape(title) + '</strong><small>' +
                html.escape(description) + '</small>' + premium_note +
                '</span><span class="iw-arrow">↗</span></a>'
            )
        return '<div class="iw-card-grid">' + ''.join(cards) + '</div>'
    module_records = _module_records(guild.id)
    command_records = _command_records(guild.id)
    metrics = (("Modules", len(module_records)), ("Active modules", sum(1 for item in module_records if item["enabled"])), ("Active commands", sum(1 for item in command_records if item["enabled"])), ("Disabled commands", sum(1 for item in command_records if not item["enabled"])))
    if section == "timezone":
        body = '<section class="card"><h1>🌐 Bot Settings</h1><p class="muted">Configure the time zone and bot language for this Discord server.</p></section>'
    else:
        body = '<section class="iw-hero"><span class="iw-kicker">IRONWOLF · CONTROL PANEL</span><h1>🐺 ' + html.escape(guild.name) + '</h1><p>Your server, organized. Manage community, security and automation from one place.</p><small>SERVER ID · ' + gid + '</small></section>'
        body += '<div class="iw-metrics">' + "".join('<div><small>' + label + '</small><strong>' + str(value) + '</strong></div>' for label, value in metrics) + '</div>'
    if section != "timezone":
        recent_changes = cfg.get("dashboard_audit_log", [])
        if not isinstance(recent_changes, list):
            recent_changes = []
        change_rows = []
        for entry in reversed(recent_changes[-5:]):
            if not isinstance(entry, dict):
                continue
            try:
                changed_at = datetime.fromisoformat(str(entry.get("timestamp", "")).replace("Z", "+00:00"))
                changed_label = changed_at.astimezone().strftime("%d.%m.%Y · %H:%M")
            except (TypeError, ValueError):
                changed_label = "Unknown time"
            change_rows.append(
                '<div class="row"><div><strong>' + html.escape(str(entry.get("action", "Änderung"))[:100]) +
                '</strong><br><small>' + html.escape(str(entry.get("details", ""))[:300]) +
                '</small></div><small class="muted">' + html.escape(changed_label) + '</small></div>'
            )
        if change_rows:
            body += '<section class="card"><h2>🧾 Was wurde zuletzt gemacht?</h2><p class="muted">Die letzten Änderungen an den Einstellungen dieses Discord-Servers.</p>' + ''.join(change_rows) + '<p><a href="/guild/' + gid + '/audit-log">Alle Änderungen ansehen →</a></p></section>'
        else:
            body += '<section class="card"><h2>🧾 Was wurde zuletzt gemacht?</h2><p class="muted">Hier erscheinen Änderungen, sobald Einstellungen über das Dashboard gespeichert werden.</p><a href="/guild/' + gid + '/audit-log">Änderungsprotokoll öffnen →</a></section>'
    if section == "overview":
        body += '<section class="iw-section"><div class="iw-heading"><div><span class="iw-kicker">SUPPORT CENTER</span><h2>🆘 Quick Support & AI</h2><p>Open either support module directly from the server dashboard.</p></div></div>' + module_cards([("🆘", "Quick Support", "Configure automatic support pings in tickets", "/quick-support"), ("🤖", "AI Assistant", "Configure the public AI assistant and server knowledge", "/ai")], True) + '</section>'
        body += '<section class="iw-section" id="all-modules"><div class="iw-heading"><div><span class="iw-kicker">COMPLETE MODULE DIRECTORY</span><h2>🧩 All Server Modules</h2><p>Discover IronWolf features by category. Open any module to configure it for your server.</p></div></div>'
        for category_title, category_items in categories:
            body += '<section class="iw-category"><h2>' + category_title + '</h2>' + module_cards(category_items) + '</section>'
    # Render the selected section immediately after the server summary. Previously
    # settings_html was built above but never appended to the response body, so
    # settings links loaded the page without displaying their target panel.
    if settings_html:
        body += settings_html
    if section == "modules":
        body += '<section class="iw-category"><h2>🧩 Module availability</h2>' + modules_html + '</section>'
    elif section == "template":
        body += '<section class="iw-category"><h2>🛠️ Create a module template</h2>' + module_form + '</section>'
    # The sidebar is the single module directory; keep the overview focused and uncluttered.
    return _render(guild.name + " · Control Center", body)



@app.route("/guild/<guild_id>/security-center")
def guild_security_center(guild_id):
    """Open the unified protection settings from the Security Center entry."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    items = [
        ("🚨", "Anti-Raid", "Erkennt ungewöhnliche Beitrittswellen und schützt vor Raids.", f"/guild/{gid}?section=security&module=anti_raid#settings-panel"),
        ("💥", "Anti-Nuke", "Schützt Rollen, Kanäle und Serverstruktur vor zerstörerischen Aktionen.", f"/guild/{gid}?section=security&module=anti_nuke#settings-panel"),
        ("🛡️", "Spam & Flood Protection", "Kombiniert AutoMod, Anti-Spam und Anti-Flood in einem starken Schutzmodul.", f"/guild/{gid}?section=security&module=automod#settings-panel"),
        ("📋", "Security Log", "Konfiguriert globale und individuelle Log-Kanäle für alle Sicherheitssysteme.", f"/guild/{gid}?section=security&module=security_log#settings-panel"),
        ("🎣", "Anti-Scam", "Erkennt verdächtige Scam-Inhalte und schädliche Links.", f"/guild/{gid}?section=security&module=anti_scam#settings-panel"),
        ("🔗", "Anti-Invite", "Kontrolliert unerlaubte Discord-Einladungslinks.", f"/guild/{gid}?section=security&module=anti_invite#settings-panel"),
        ("🧱", "Anti-Link / Webhook", "Kontrolliert Links und Nachrichten von Webhooks.", f"/guild/{gid}?section=security&module=anti_link#settings-panel"),
        ("📡", "Ping Protection", "Schützt ausgewählte Nutzer und Rollen vor Mention-Spam.", f"/guild/{gid}?section=security&module=ping#settings-panel"),
        ("👤", "Anti-Alt", "Prüft neue Accounts und verdächtige Beitritte.", f"/guild/{gid}?section=security&module=anti_alt#settings-panel"),
        ("🍯", "Honeypot", "Konfiguriert geschützte Köder-Kanäle.", f"/guild/{gid}/honeypot"),
        ("🧪", "Security Lab", "Führt sichere, nicht-destruktive Sicherheitschecks aus.", f"/guild/{gid}/security-lab"),
    ]
    cards = ''.join(
        '<a class="security-menu-card" href="' + href + '"><span class="security-menu-icon">' + icon +
        '</span><span><strong>' + html.escape(title) + '</strong><small>' + html.escape(description) +
        '</small></span><span class="security-menu-arrow">↗</span></a>'
        for icon, title, description, href in items
    )
    body = (
        '<section class="iw-hero"><span class="iw-kicker">IRONWOLF · SECURITY CENTER</span>'
        '<h1>🛡️ Security & Protection</h1>'
        '<p>Wähle ein Schutzmodul aus, um dessen Einstellungen direkt zu öffnen.</p></section>'
        '<style>.security-menu-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(245px,1fr));gap:14px;margin-top:22px}'
        '.security-menu-card{display:flex;align-items:center;gap:14px;min-height:94px;padding:17px;border:1px solid var(--border);'
        'border-radius:15px;background:linear-gradient(145deg,rgba(91,141,255,.10),rgba(127,127,127,.035));'
        'text-decoration:none;color:var(--text);transition:transform .18s,border-color .18s}'
        '.security-menu-card:hover{transform:translateY(-2px);border-color:var(--accent)}'
        '.security-menu-icon{font-size:27px}.security-menu-card strong{display:block;font-size:15px}'
        '.security-menu-card small{display:block;color:var(--muted);font-size:12px;margin-top:5px;line-height:1.45}'
        '.security-menu-arrow{margin-left:auto;color:var(--accent);font-size:18px}</style>'
        '<section class="security-menu-grid">' + cards + '</section>'
        '<p style="margin-top:22px"><a class="button secondary" href="/guild/' + gid + '">← Zur Serverübersicht</a></p>'
    )
    return _render(guild.name + " · Security Center", body)


@app.route("/guild/<guild_id>/security-lab", methods=["GET", "POST"])
def guild_security_lab(guild_id):
    """Run real, non-destructive Discord security checks and publish their report."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    result_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Please reload the page.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Administrator or Manage Server permission required.")
        scenario = request.form.get("scenario", "all").strip().lower()
        cases = {
            "raid": ("Anti-Raid", bool(cfg.get("anti_raid_enabled")), "The real Anti-Raid setting is enabled."),
            "nuke": ("Anti-Nuke", bool(cfg.get("anti_nuke_enabled")), "The real Anti-Nuke setting is enabled."),
            "links": ("AutoMod", bool(cfg.get("automod_enabled")), "The real AutoMod setting is enabled."),
        }
        if scenario not in {"all", *cases.keys()}:
            abort(400, "Invalid security test scenario.")
        selected = list(cases.items()) if scenario == "all" else [(scenario, cases[scenario])]

        async def _run_live_checks():
            live_guild = _bot.get_guild(guild.id)
            if live_guild is None:
                raise RuntimeError("The bot is not connected to this Discord server.")
            me = live_guild.me
            if me is None:
                raise RuntimeError("The bot's server member could not be loaded.")
            findings = []
            for key, (label, enabled, detail) in selected:
                findings.append((label, enabled, detail))
            permission_checks = [
                ("View channels", me.guild_permissions.view_channel),
                ("View audit log", me.guild_permissions.view_audit_log),
                ("Manage messages (AutoMod)", me.guild_permissions.manage_messages),
                ("Moderate members (timeouts)", me.guild_permissions.moderate_members),
                ("Manage roles (role-based protections)", me.guild_permissions.manage_roles),
            ]
            security_channel_id = cfg.get("security_log_channel")
            log_channel = live_guild.get_channel(int(security_channel_id)) if security_channel_id else None
            log_ready = isinstance(log_channel, discord.TextChannel)
            if log_ready:
                perms = log_channel.permissions_for(me)
                log_ready = perms.view_channel and perms.send_messages and perms.embed_links
            return findings, permission_checks, log_channel if log_ready else None

        try:
            future = asyncio.run_coroutine_threadsafe(_run_live_checks(), _bot.loop)
            findings, permission_checks, log_channel = future.result(timeout=25)
        except Exception as exc:
            abort(400, "Live Discord check failed: " + (str(exc) or type(exc).__name__)[:250])

        passed = sum(1 for _, enabled, _ in findings if enabled)
        permission_passed = sum(1 for _, ok in permission_checks if ok)
        status_lines = []
        for label, enabled, detail in findings:
            status_lines.append(("PASS" if enabled else "WARN", label, detail if enabled else "This protection is currently disabled in the server settings."))
        for label, ok in permission_checks:
            status_lines.append(("PASS" if ok else "WARN", label, "Discord permission is granted." if ok else "The bot is missing this Discord permission."))

        published = False
        if log_channel is not None:
            async def _publish_report():
                embed = discord.Embed(
                    title="🧪 IronWolf Security Lab · Live Check",
                    description=f"Real permission/configuration checks run by {actor} ({actor.id}). No members, roles, channels or permissions were changed.",
                    color=discord.Color.green() if passed == len(findings) and permission_passed == len(permission_checks) else discord.Color.orange(),
                    timestamp=datetime.now(timezone.utc),
                )
                for status, label, detail in status_lines:
                    embed.add_field(name=f"{'✅' if status == 'PASS' else '⚠️'} {label}", value=detail[:900], inline=False)
                embed.set_footer(text="Live Discord checks · Non-destructive")
                await log_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            try:
                asyncio.run_coroutine_threadsafe(_publish_report(), _bot.loop).result(timeout=20)
                published = True
            except Exception:
                published = False

        result_html = '<section class="card"><h2>🧪 Live Discord results</h2><p class="muted">These checks ran against the connected Discord server and its actual bot permissions. No destructive action was performed.</p>'
        for status, label, detail in status_lines:
            result_html += '<div class="notice"><strong>' + ('✅ PASS' if status == "PASS" else '⚠️ CHECK') + ' · ' + html.escape(label) + '</strong><br>' + html.escape(detail) + '</div>'
        result_html += '<p><strong>Enabled protections:</strong> ' + str(passed) + '/' + str(len(findings)) + '<br><strong>Granted bot permissions:</strong> ' + str(permission_passed) + '/' + str(len(permission_checks)) + '<br><strong>Security log report:</strong> ' + ('Posted in #' + html.escape(log_channel.name) if published else 'Not posted — configure a security log channel and grant Send Messages + Embed Links.') + '</p><p class="muted">This validates configuration and current Discord permissions. It does not generate fake raids, delete channels, or test real-time blocking against an attack.</p></section>'

    body = (
        '<section class="card"><span class="pill">IRONWOLF · SECURITY LAB</span>'
        '<h1 style="margin-top:12px">🧪 Security Lab</h1>'
        '<p class="muted">Run live, non-destructive checks against this Discord server. The bot checks real protection settings and Discord permissions, then posts a report to the configured security log channel.</p>'
        + result_html +
        '<section class="card"><h2>Run live security checks</h2><form method="post">' + _csrf_field() +
        '<label for="scenario">Check</label><select id="scenario" name="scenario">'
        '<option value="all">Full security check</option>'
        '<option value="raid">Anti-Raid</option>'
        '<option value="nuke">Anti-Nuke</option>'
        '<option value="links">AutoMod</option>'
        '</select><button type="submit">🧪 Run live check</button></form>'
        '<p class="muted">Requires Administrator or Manage Server permission. The test performs real read-only checks and writes a report to Discord; it does not launch attacks or change server settings.</p>'
        '<p><a class="button" href="/guild/' + gid + '?section=security#settings-panel">🛡️ Open Security Settings</a> '
        '<a class="button secondary" href="/guild/' + gid + '">← Back to server overview</a></p></section>'
    )
    return _render(guild.name + " · Security Lab", body)


@app.route("/guild/<guild_id>/honeypot", methods=["GET", "POST"])
def guild_honeypot(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        channel_raw = request.form.get("channel_id", "").strip()
        action = request.form.get("honeypot_action", "kick").strip().lower()
        message = request.form.get("honeypot_message", "").strip()
        enabled = request.form.get("honeypot_enabled") == "on"
        valid_channels = {str(ch.id): ch for ch in guild.text_channels}
        if channel_raw not in valid_channels:
            abort(400, "Bitte wähle einen gültigen Honeypot-Textkanal.")
        if action not in {"warn", "ban", "kick", "timeout"}:
            abort(400, "Ungültige Schutzaktion.")
        if not message or len(message) > 1900:
            abort(400, "Die Honeypot-Nachricht muss zwischen 1 und 1900 Zeichen lang sein.")
        channel = valid_channels[channel_raw]
        me = guild.me
        if enabled and (me is None or not channel.permissions_for(me).view_channel or not channel.permissions_for(me).read_message_history or not me.guild_permissions.ban_members and action == "ban" or not me.guild_permissions.kick_members and action == "kick" or not me.guild_permissions.moderate_members and action == "timeout"):
            abort(400, "Dem Bot fehlen erforderliche Kanal- oder Moderationsrechte für die gewählte Aktion.")
        cfg["honeypot_channel"] = int(channel_raw)
        cfg["honeypot_action"] = action
        cfg["honeypot_message"] = message
        cfg["honeypot_enabled"] = enabled
        valid_roles = {str(role.id) for role in guild.roles if not role.is_default() and not role.managed}
        valid_channels = {str(ch.id) for ch in guild.text_channels}
        selected_roles = list(dict.fromkeys(request.form.getlist("honeypot_whitelist_roles")))[:100]
        selected_channels = list(dict.fromkeys(request.form.getlist("honeypot_whitelist_channels")))[:100]
        if any(value not in valid_roles for value in selected_roles) or any(value not in valid_channels for value in selected_channels):
            abort(400, "Ungültige Honeypot-Whitelist-Auswahl.")
        cfg["protection_honeypot_whitelist_role_ids"] = [int(value) for value in selected_roles]
        cfg["protection_honeypot_whitelist_channel_ids"] = [int(value) for value in selected_channels]
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Honeypot-Modul", session.get("user_id"), f"Honeypot {'aktiviert' if enabled else 'deaktiviert'}; Kanal #{channel.name}; Aktion {action}")
        if request.form.get("action") == "publish":
            async def _publish_honeypot():
                embed = discord.Embed(
                    title="🍯 IronWolf · Honeypot",
                    description=message,
                    color=discord.Color.orange(),
                    timestamp=datetime.now(timezone.utc),
                )
                embed.add_field(name="Ausgewählte Aktion", value=str(cfg.get("honeypot_action", "kick")).upper(), inline=False)
                stats = _config.setdefault("honeypot_stats", {}).setdefault(str(guild.id), {"ban": 0, "kick": 0, "timeout": 0, "warn": 0})
                embed.add_field(name="🍯 Zähler · Ban", value=str(stats.get("ban", 0)), inline=True)
                embed.add_field(name="👢 Zähler · Kick", value=str(stats.get("kick", 0)), inline=True)
                embed.add_field(name="⏳ Zähler · Timeout", value=str(stats.get("timeout", 0)), inline=True)
                embed.add_field(name="⚠️ Zähler · Warnungen", value=str(stats.get("warn", 0)), inline=True)
                embed.set_footer(text="Sicherheits-System · IronWolf")
                posted = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                cfg["honeypot_message_id"] = posted.id
                _save_json(data_path("config.json"), _config)
                return posted
            try:
                asyncio.run_coroutine_threadsafe(_publish_honeypot(), _bot.loop).result(timeout=20)
            except Exception as exc:
                abort(400, "Honeypot-Nachricht konnte nicht veröffentlicht werden: " + (str(exc) or type(exc).__name__)[:200])
            return redirect(url_for("guild_honeypot", guild_id=gid, saved="published"))
        return redirect(url_for("guild_honeypot", guild_id=gid, saved="1"))
    channels = _guild_channels(guild)
    selected = str(cfg.get("honeypot_channel") or "")
    channel_options = '<option value="">— Honeypot-Kanal auswählen —</option>' + ''.join(
        '<option value="' + str(cid) + '"' + (' selected' if str(cid) == selected else '') + '>' + html.escape(name) + '</option>'
        for cid, name in channels
    )
    action = str(cfg.get("honeypot_action", "kick")).lower()
    action_options = ''.join('<option value="' + value + '"' + (' selected' if action == value else '') + '>' + label + '</option>' for value, label in [("warn", "Warnung"), ("kick", "Kick"), ("ban", "Ban"), ("timeout", "Timeout")])
    enabled = " checked" if cfg.get("honeypot_enabled", False) else ""
    message = html.escape(str(cfg.get("honeypot_message") or "🍯 **Honeypot aktiv**\nDieser Kanal dient der Sicherheitsüberwachung. Bitte hier nicht schreiben."))
    success = {"1": "Einstellungen gespeichert.", "published": "Honeypot-Nachricht veröffentlicht."}.get(request.args.get("saved", ""), "")
    body = '<span class="pill">IRONWOLF · SECURITY</span><h1 style="margin-top:12px">🍯 Honeypot-Schutz</h1><p class="muted">Wie bei Honeypot-Bots dient dieser Lockkanal als Falle: Normale Mitglieder sollen dort nicht schreiben. Wenn jemand es trotzdem tut, führt IronWolf die gewählte Aktion aus. Stelle sicher, dass der Kanal für normale Mitglieder verborgen ist und nur der Bot ihn lesen kann.</p>'
    if success:
        body += '<div class="notice">✅ ' + html.escape(success) + '</div>'
    body += '<section class="card"><h2>Honeypot konfigurieren</h2><form method="post">' + _csrf_field()
    body += '<label for="channel_id">Versteckter Honeypot-Textkanal</label><select id="channel_id" name="channel_id" required>' + channel_options + '</select>'
    body += '<label for="honeypot_action">Aktion bei Nachricht</label><select id="honeypot_action" name="honeypot_action">' + action_options + '</select>'
    body += '<label for="honeypot_message">Nachricht für den Honeypot-Kanal</label><textarea id="honeypot_message" name="honeypot_message" maxlength="1900" rows="5" required>' + message + '</textarea>'
    body += '<div class="check"><input type="checkbox" id="honeypot_enabled" name="honeypot_enabled"' + enabled + '><label for="honeypot_enabled">Honeypot-Schutz aktivieren</label></div>'
    body += '<h3>🍯 Honeypot-Whitelist</h3><p class="muted">Diese Ausnahmen gelten nur für Honeypot. Suche nach Namen und hake die gewünschten Einträge an.</p>'
    honey_roles = _guild_roles(guild)
    body += _whitelist_picker("honeypot_whitelist_roles", honey_roles, cfg.get("protection_honeypot_whitelist_role_ids", []), "Ausgenommene Rollen", "wl-honeypot-roles")
    body += _whitelist_picker("honeypot_whitelist_channels", channels, cfg.get("protection_honeypot_whitelist_channel_ids", []), "Ausgenommene Kanäle", "wl-honeypot-channels")
    body += '<p class="muted">Hinweis: Die Schutzaktion wird nur auf normale Mitglieder angewendet; Serverinhaber und Administratoren werden vom vorhandenen Bot-Handler ausgenommen.</p>'
    body += '<button type="submit" name="action" value="save">💾 Einstellungen speichern</button> <button type="submit" name="action" value="publish" class="secondary">📨 Nachricht veröffentlichen</button></form></section>'
    body += '<p><a class="button secondary" href="/guild/' + gid + '">← Zur Serververwaltung</a></p>'
    return _render(guild.name + " · Honeypot", body)


@app.route("/guild/<guild_id>/reaction-roles", methods=["GET", "POST"])
def guild_reaction_roles(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_roles):
            abort(403, "Du brauchst Administrator- oder Rollen-verwalten-Rechte.")
        action = request.form.get("action", "add").strip()
        records = cfg.setdefault("reaction_roles", [])
        if not isinstance(records, list):
            records = []
            cfg["reaction_roles"] = records
        if action == "delete":
            record_id = request.form.get("record_id", "").strip()
            cfg["reaction_roles"] = [item for item in records if str(item.get("id")) != record_id]
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Reaktionsrollen", session.get("user_id"), "Reaktionsrolle gelöscht: " + record_id[:80])
            return redirect(url_for("guild_reaction_roles", guild_id=gid, saved="deleted"))
        if action != "add":
            abort(400, "Unbekannte Aktion.")
        channel_raw = request.form.get("channel_id", "").strip()
        message_text = request.form.get("message_text", "").strip()
        role_raw = request.form.get("role_id", "").strip()
        emoji = (request.form.get("emoji", "").strip() or request.form.get("emoji_manual", "").strip())
        valid_channels = {str(item.id): item for item in guild.text_channels}
        valid_roles = {str(item.id): item for item in guild.roles}
        if channel_raw not in valid_channels:
            abort(400, "Please select a valid text channel.")
        if role_raw not in valid_roles or not role_raw:
            abort(400, "Bitte eine gültige Rolle auswählen.")
        if not message_text or len(message_text) > 2000:
            abort(400, "Bitte gib eine Nachricht mit 1 bis 2000 Zeichen ein.")
        if len(emoji) > 100:
            abort(400, "Emoji must be 100 characters or fewer.")
        role = valid_roles[role_raw]
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles or role >= me.top_role:
            abort(400, "Der Bot benötigt „Rollen verwalten“ und seine höchste Rolle muss über der ausgewählten Rolle liegen.")
        channel = valid_channels[channel_raw]
        async def _configure_reaction_role():
            message = await channel.send(message_text, allowed_mentions=discord.AllowedMentions.none())
            if emoji:
                await message.add_reaction(emoji)
            return message.id
        try:
            message_id = asyncio.run_coroutine_threadsafe(_configure_reaction_role(), _bot.loop).result(timeout=20)
        except discord.Forbidden:
            abort(403, "Der Bot darf in diesem Kanal keine Nachricht senden oder darauf reagieren.")
        except (discord.HTTPException, ValueError) as exc:
            abort(400, "Nachricht oder Emoji konnte nicht verarbeitet werden: " + str(exc)[:200])
        message_raw = str(message_id)
        records.append({"id": secrets.token_hex(8), "channel_id": int(channel_raw), "message_id": message_id, "emoji": emoji, "role_id": int(role_raw)})
        _save_json(data_path("config.json"), _config)
        emoji_label = emoji or "Any emoji"
        _audit_dashboard_change(guild.id, "Reaction Roles", session.get("user_id"), f"Reaction role created: {emoji_label} -> {role.name} on message {message_raw}")
        return redirect(url_for("guild_reaction_roles", guild_id=gid, saved="added"))
    records = cfg.get("reaction_roles", [])
    if not isinstance(records, list):
        records = []
    channels = _guild_channels(guild)
    roles = _guild_roles(guild)
    channel_options = '<option value="">— Textkanal auswählen —</option>' + ''.join(f'<option value="{cid}">{html.escape(name)}</option>' for cid, name in channels)
    role_options = '<option value="">— Rolle auswählen —</option>' + ''.join(f'<option value="{rid}">{html.escape(name)}</option>' for rid, name in roles)
    server_emojis = sorted(guild.emojis, key=lambda item: item.name.lower())
    emoji_options = '<option value="">— Server-Emoji auswählen —</option>' + ''.join(
        f'<option value="{html.escape(str(item), quote=True)}">{html.escape(item.name)} {html.escape(str(item))}</option>'
        for item in server_emojis
    )
    body = '<span class="pill">IRONWOLF · SERVER CONTROL</span><h1 style="margin-top:12px">🎭 Reaction Roles</h1><p class="muted">Write your message, choose a channel and role, and optionally select an emoji. If you leave the emoji empty, reactions with any emoji will grant the role. Removing a reaction removes the role.</p>'
    if request.args.get("saved") == "added":
        body += '<div class="notice">✅ Reaction role saved and message sent.</div>'
    elif request.args.get("saved") == "deleted":
        body += '<div class="notice">✅ Reaktionsrolle gelöscht.</div>'
    body += '<section class="card"><h2>＋ Create reaction role & send message</h2><form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="add">'
    body += '<label for="channel_id">Textkanal</label><select id="channel_id" name="channel_id" required>' + channel_options + '</select>'
    body += '<label for="message_text">Deine Nachricht</label><textarea id="message_text" name="message_text" required maxlength="2000" rows="5" placeholder="Schreibe hier die Nachricht, die im ausgewählten Kanal erscheinen soll …"></textarea><small>Maximal 2000 Zeichen. Die Nachricht wird vom Bot gesendet.</small>'
    body += '<label for="emoji">Server emoji (optional)</label><select id="emoji" name="emoji">' + emoji_options + '</select>'
    if not server_emojis:        body += '<p class="muted">Auf diesem Server sind keine benutzerdefinierten Emojis verfügbar. Du kannst stattdessen ein normales Emoji eingeben.</p>'
    body += '<label for="emoji_manual">Or enter an emoji manually (optional)</label><input id="emoji_manual" name="emoji_manual" type="text" maxlength="100" placeholder="e.g. ✅ (overrides the selection)"><small>Leave both emoji fields empty to accept every emoji reaction.</small>'
    body += '<label for="role_id">Role to assign</label><select id="role_id" name="role_id" required>' + role_options + '</select><button type="submit">📨 Nachricht senden & Reaktionsrolle erstellen</button></form></section>'
    body += '<section class="card"><h2>📋 Configured reaction roles</h2>'
    if not records:
        body += '<p class="muted">Noch keine Reaktionsrollen eingerichtet.</p>'
    else:
        body += '<div style="overflow-x:auto"><table><thead><tr><th>Emoji</th><th>Rolle</th><th>Kanal</th><th>Nachrichten-ID</th><th>Aktion</th></tr></thead><tbody>'
        for item in records:
            role = guild.get_role(int(item.get("role_id", 0))) if str(item.get("role_id", "")).isdigit() else None
            channel = guild.get_channel(int(item.get("channel_id", 0))) if str(item.get("channel_id", "")).isdigit() else None
            body += '<tr><td>' + html.escape(str(item.get("emoji", "")) or "Any emoji") + '</td><td>' + html.escape(role.name if role else "Gelöschte Rolle") + '</td><td>' + html.escape("#" + channel.name if channel else "Gelöschter Kanal") + '</td><td><code>' + html.escape(str(item.get("message_id", ""))) + '</code></td><td><form method="post" style="margin:0" onsubmit="return confirm(\'Diese Reaktionsrolle löschen?\')">' + _csrf_field() + '<input type="hidden" name="action" value="delete"><input type="hidden" name="record_id" value="' + html.escape(str(item.get("id", "")), quote=True) + '"><button type="submit" class="secondary">Löschen</button></form></td></tr>'
        body += '</tbody></table></div>'
    body += '</section><p><a class="button secondary" href="/guild/' + gid + '">← Zur Serververwaltung</a></p>'
    return _render(guild.name + " · Reaktionsrollen", body)


@app.route("/guild/<guild_id>/feedback", methods=["GET", "POST"])
def guild_feedback(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        action = request.form.get("action", "save").strip()
        title = request.form.get("title", "Feedback").strip()[:45] or "Feedback"
        description = request.form.get("description", "").strip()[:4000]
        channel_raw = request.form.get("channel_id", "").strip()
        panel_channel_raw = request.form.get("panel_channel_id", "").strip()
        enabled = request.form.get("enabled") == "on"
        valid_channels = {str(item.id): item for item in guild.text_channels}
        if channel_raw not in valid_channels:
            abort(400, "Bitte wähle einen gültigen Kanal für eingehendes Feedback.")
        if panel_channel_raw not in valid_channels:
            panel_channel_raw = str(cfg.get("feedback_panel_channel_id") or channel_raw)
        if panel_channel_raw not in valid_channels:
            abort(400, "Bitte wähle einen gültigen Kanal für das Feedback-Panel.")
        channel = valid_channels[channel_raw]
        panel_channel = valid_channels[panel_channel_raw]
        me = guild.me
        for target in (channel, panel_channel):
            if me is None or not target.permissions_for(me).send_messages or not target.permissions_for(me).embed_links:
                abort(400, "Der Bot benötigt in beiden Feedback-Kanälen die Rechte „Nachrichten senden“ und „Links einbetten“.")
        cfg["feedback_title"] = title
        cfg["feedback_description"] = description
        cfg["feedback_channel_id"] = int(channel_raw)
        cfg["feedback_submission_channel_id"] = int(channel_raw)
        cfg["feedback_panel_channel_id"] = int(panel_channel_raw)
        cfg["feedback_enabled"] = enabled
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Feedback-Modul", session.get("user_id"), f"Feedback {'aktiviert' if enabled else 'deaktiviert'}; Zielkanal #{channel.name}")
        if action == "publish":
            if not enabled:
                abort(400, "Enablediere das Modul, bevor du das Feedback-Panel veröffentlichst.")
            embed = discord.Embed(
                title=title,
                description=description or "Klicke auf den Button, um anonym dein Feedback abzugeben.",
                color=discord.Color.blurple(),
            )
            embed.set_footer(text="IronWolf · Feedback")
            async def _publish_feedback_panel():
                return await panel_channel.send(embed=embed, view=_bot.AnonymousFeedbackView(), allowed_mentions=discord.AllowedMentions.none())
            try:
                asyncio.run_coroutine_threadsafe(_publish_feedback_panel(), _bot.loop).result(timeout=20)
            except Exception as exc:
                abort(400, "Feedback-Panel konnte nicht gesendet werden: " + (str(exc) or type(exc).__name__)[:250])
            _audit_dashboard_change(guild.id, "Feedback-Modul", session.get("user_id"), f"Feedback-Panel in #{panel_channel.name} veröffentlicht; Einsendungen nach #{channel.name}")
            return redirect(url_for("guild_feedback", guild_id=gid, saved="published"))
        return redirect(url_for("guild_feedback", guild_id=gid, saved="saved"))
    channels = _guild_channels(guild)
    selected_channel = str(cfg.get("feedback_submission_channel_id") or cfg.get("feedback_channel_id") or "")
    selected_panel_channel = str(cfg.get("feedback_panel_channel_id") or selected_channel)
    channel_options = '<option value="">— Kanal auswählen —</option>' + ''.join(
        '<option value="' + str(cid) + '"' + (' selected' if str(cid) == selected_channel else '') + '>' + html.escape(name) + '</option>'
        for cid, name in channels
    )
    panel_channel_options = '<option value="">— Panel-Kanal auswählen —</option>' + ''.join(
        '<option value="' + str(cid) + '"' + (' selected' if str(cid) == selected_panel_channel else '') + '>' + html.escape(name) + '</option>'
        for cid, name in channels
    )
    title_value = html.escape(str(cfg.get("feedback_title") or "💬 Feedback"), quote=True)
    description_value = html.escape(str(cfg.get("feedback_description") or "Deine Meinung ist uns wichtig. Klicke auf den Button, um anonym Feedback abzugeben."), quote=True)
    checked = " checked" if cfg.get("feedback_enabled", False) else ""
    body = '<span class="pill">IRONWOLF · SERVER CONTROL</span><h1 style="margin-top:12px">💬 Anonymes Feedback</h1>'
    body += '<p class="muted">Titel, Description und Zielkanal konfigurieren. Mitglieder öffnen über den Button ein Formular; die Einsendung wird ohne Discord-Namen oder Nutzer-ID im gewählten Kanal veröffentlicht.</p>'
    if request.args.get("saved") == "saved":
        body += '<div class="notice">✅ Feedback-Einstellungen gespeichert.</div>'
    elif request.args.get("saved") == "published":
        body += '<div class="notice">✅ Feedback-Panel wurde im ausgewählten Kanal veröffentlicht.</div>'
    body += '<section class="card"><h2>⚙️ Feedback-Modul einstellen</h2><form method="post">' + _csrf_field()
    body += '<input type="hidden" name="action" value="save"><label for="title">Titel der Nachricht</label><input id="title" name="title" maxlength="45" required value="' + title_value + '">'
    body += '<label for="description">Description</label><textarea id="description" name="description" maxlength="4000" rows="5">' + description_value + '</textarea>'
    body += '<label for="channel_id">Kanal für abgesendete Feedback-Nachrichten</label><select id="channel_id" name="channel_id" required>' + channel_options + '</select>'
    body += '<label for="panel_channel_id">Kanal, in dem das Feedback-Panel veröffentlicht wird</label><select id="panel_channel_id" name="panel_channel_id" required>' + panel_channel_options + '</select>'
    body += '<div class="check"><input id="enabled" type="checkbox" name="enabled"' + checked + '><label for="enabled">Feedback-Modul aktivieren</label></div>'
    body += '<button type="submit">💾 Einstellungen speichern</button></form>'
    body += '<form method="post" style="margin-top:14px">' + _csrf_field() + '<input type="hidden" name="action" value="publish">'
    body += '<input type="hidden" name="title" value="' + title_value + '"><input type="hidden" name="description" value="' + description_value + '"><input type="hidden" name="channel_id" value="' + html.escape(selected_channel, quote=True) + '"><input type="hidden" name="panel_channel_id" value="' + html.escape(selected_panel_channel, quote=True) + '">'
    body += '<input type="hidden" name="enabled" value="' + ('on' if cfg.get("feedback_enabled", False) else '') + '">'
    body += '<button type="submit" class="secondary">📨 Feedback-Panel im ausgewählten Kanal veröffentlichen</button></form></section>'
    body += '<section class="card"><h2>🔒 Anonymität</h2><p>Im Feedback-Kanal werden nur der Feedback-Text, der konfigurierte Titel und der Zeitpunkt angezeigt. Der Bot hängt keine Absender-ID und keinen Benutzernamen an. Beachte: Discord selbst und Server-Administratoren mit Zugriff auf Logs oder externe Protokolle können außerhalb dieser Nachricht eventuell technische Informationen sehen.</p></section>'
    body += '<p><a class="button secondary" href="/guild/' + gid + '">← Zur Serververwaltung</a></p>'
    return _render(guild.name + " · Feedback-Modul", body)


@app.route("/guild/<guild_id>/roles/create", methods=["POST"])
def guild_create_role(guild_id):
    """Create a Discord role from the dashboard so it can be used in role buttons."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    if not _csrf_ok():
        abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
    actor = guild.get_member(int(session.get("user_id", "0")))
    if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_roles):
        abort(403, "Du brauchst Administrator- oder Rollen-verwalten-Rechte.")
    bot_member = guild.me
    if bot_member is None or not bot_member.guild_permissions.manage_roles:
        abort(403, "Der Bot benötigt die Discord-Berechtigung „Rollen verwalten“.")
    name = request.form.get("role_name", "").strip()[:100]
    if not name:
        abort(400, "Bitte gib einen Namen für die neue Rolle ein.")
    color_raw = request.form.get("role_color", "#5865F2").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", color_raw):
        abort(400, "Bitte wähle eine gültige Role color.")
    async def _create():
        return await guild.create_role(name=name, colour=discord.Colour(int(color_raw, 16)), reason=f"Dashboard-Rolle erstellt von {actor}")
    try:
        created = asyncio.run_coroutine_threadsafe(_create(), _bot.loop).result(timeout=20)
    except Exception as exc:
        print(f"[DASHBOARD] Role creation failed in guild {guild_id}: {type(exc).__name__}: {exc}", flush=True)
        abort(502, "Die Rolle konnte nicht erstellt werden. Prüfe Bot-Rechte und die Rollenposition in Discord.")
    _audit_dashboard_change(guild.id, "Discord-Rolle erstellt", session.get("user_id"), created.name)
    return redirect(url_for("guild_page", guild_id=str(guild.id), section="roles", role_created="1"))


@app.route("/guild/<guild_id>/ping-protection", methods=["GET", "POST"])
def guild_ping_protection(guild_id):
    """Configure protected role/member mentions for this guild."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _config.setdefault(gid, {})
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")

        # The X next to a protected role removes it immediately from the protection list.
        remove_role_id = request.form.get("remove_protected_role_id", "").strip()
        if remove_role_id:
            if not remove_role_id.isdigit():
                abort(400, "Ungültige Rolle.")
            current_roles = {str(value) for value in cfg.get("ping_protected_role_ids", [])}
            if remove_role_id not in current_roles:
                abort(400, "Diese Rolle ist nicht als geschützt eingetragen.")
            cfg["ping_protected_role_ids"] = sorted(
                int(value) for value in current_roles if value != remove_role_id
            )
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Ping-Schutz", session.get("user_id"), f"Geschützte Rolle {remove_role_id} entfernt")
            return redirect(url_for("guild_ping_protection", guild_id=gid, saved="1"))

        valid_role_ids = {str(role.id) for role in guild.roles if not role.is_default() and not role.managed}
        valid_member_ids = {str(member.id) for member in guild.members if not member.bot}
        selected_roles = request.form.getlist("protected_role_ids")
        selected_members = request.form.getlist("protected_member_ids")
        if any(value not in valid_role_ids for value in selected_roles):
            abort(400, "Ungültige geschützte Rolle ausgewählt.")
        if any(value not in valid_member_ids for value in selected_members):
            abort(400, "Ungültige geschützte Person ausgewählt. Falls sie fehlt, muss der Bot die Mitgliederliste laden können.")
        if len(set(selected_roles)) > 10:
            abort(400, "Du kannst maximal 10 Rollen gleichzeitig vor Pings schützen.")
        if len(set(selected_members)) > 10:
            abort(400, "Du kannst maximal 10 Personen gleichzeitig vor Pings schützen.")

        # Protection starts fully off and with no protected roles or members.
        cfg["ping_protection_enabled"] = request.form.get("ping_protection_enabled") == "on"
        cfg["ping_protected_role_ids"] = sorted({int(value) for value in selected_roles})
        cfg["ping_protected_member_ids"] = sorted({int(value) for value in selected_members})
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Ping-Schutz", session.get("user_id"),
            ("aktiviert" if cfg["ping_protection_enabled"] else "deaktiviert") +
            f"; {len(selected_roles)} Rollen, {len(selected_members)} Personen geschützt")
        return redirect(url_for("guild_ping_protection", guild_id=gid, saved="1"))

    protected_roles = {str(value) for value in cfg.get("ping_protected_role_ids", [])}
    protected_members = {str(value) for value in cfg.get("ping_protected_member_ids", [])}
    role_options = ''.join(
        '<label class="check ping-choice" data-search="' + html.escape(role.name.casefold(), quote=True) + '" style="display:flex;align-items:center;gap:10px;padding:8px 10px;border:1px solid var(--border,#ddd);border-radius:8px;margin:5px 0">'
        '<input type="checkbox" name="protected_role_ids" value="' + str(role.id) + '"' + (' checked' if str(role.id) in protected_roles else '') + '>'
        '<span>' + html.escape(role.name) + '</span></label>'
        for role in sorted(guild.roles, key=lambda item: item.position, reverse=True)
        if not role.is_default() and not role.managed
    )
    member_options = ''.join(
        '<label class="check ping-choice" data-search="' + html.escape((member.display_name + ' ' + str(member.id)).casefold(), quote=True) + '" style="display:flex;align-items:center;gap:10px;padding:8px 10px;border:1px solid var(--border,#ddd);border-radius:8px;margin:5px 0">'
        '<input type="checkbox" name="protected_member_ids" value="' + str(member.id) + '"' + (' checked' if str(member.id) in protected_members else '') + '>'
        '<span>' + html.escape(member.display_name) + ' <small class="muted">(' + str(member.id) + ')</small></span></label>'
        for member in sorted(guild.members, key=lambda item: item.display_name.casefold())
        if not member.bot
    )
    protected_role_rows = ''.join(
        '<div class="check" style="display:flex;align-items:center;justify-content:space-between;gap:12px">'
        '<span>' + html.escape(guild.get_role(int(role_id)).name if role_id.isdigit() and guild.get_role(int(role_id)) else "Unbekannte Rolle") + '</span>'
        '<button type="submit" name="remove_protected_role_id" value="' + html.escape(role_id) + '" class="button secondary" formnovalidate aria-label="Rolle aus Ping-Schutz entfernen" title="Nicht mehr schützen">✕</button></div>'
        for role_id in sorted(protected_roles)
    )
    if not protected_role_rows:
        protected_role_rows = '<p class="muted">Noch keine geschützten Rollen hinzugefügt.</p>'
    protected_member_names = [
        html.escape(member.display_name) for member in guild.members
        if not member.bot and str(member.id) in protected_members
    ]
    if not protected_member_names:
        protected_member_summary = '<p class="muted">Noch keine geschützten Personen hinzugefügt.</p>'
    else:
        protected_member_summary = '<p class="muted">Geschützte Personen: ' + ', '.join(protected_member_names) + '</p>'
    enabled = " checked" if cfg.get("ping_protection_enabled", False) else ""
    success = '<div class="notice">✅ Ping-Schutz-Einstellungen gespeichert.</div>' if request.args.get("saved") == "1" else ""
    body = (
        '<section class="card"><span class="pill">IRONWOLF · SECURITY</span><h1>🛡️ Ping-Schutz</h1>'
        '<p class="muted">Standardmäßig ist der Ping-Schutz ausgeschaltet und es sind keine Rollen oder Personen geschützt. Schalte ihn manuell ein und wähle die gewünschten Rollen oder Personen aus.</p>' + success +
        '<form method="post">' + _csrf_field() +
        '<div class="check"><input type="checkbox" id="ping_protection_enabled" name="ping_protection_enabled"' + enabled + '><label for="ping_protection_enabled">Ping-Schutz aktivieren</label></div>'
        '<h3>Geschützte Rollen <small class="muted">(max. 10)</small></h3>'
        '<input type="search" id="role_search" placeholder="🔎 Rolle suchen…" style="width:100%;margin:6px 0 10px" oninput="filterPingChoices(\'role_choices\',this.value)">'
        '<div id="role_choices" style="max-height:260px;overflow:auto;padding:4px">' + (role_options or '<p class="muted">Keine Rollen verfügbar.</p>') + '</div>'
        '<p class="muted"><span id="role_count">0</span>/10 Rollen ausgewählt. Einfach anklicken, kein Strg/Cmd nötig.</p>'
        '<h3>Aktuell geschützte Rollen</h3>' + ''.join(protected_role_rows) +
        '<h3>Geschützte Personen <small class="muted">(max. 10)</small></h3>'
        '<input type="search" id="member_search" placeholder="🔎 Person oder ID suchen…" style="width:100%;margin:6px 0 10px" oninput="filterPingChoices(\'member_choices\',this.value)">'
        '<div id="member_choices" style="max-height:300px;overflow:auto;padding:4px">' + (member_options or '<p class="muted">Keine Personen verfügbar.</p>') + '</div>'
        '<p class="muted"><span id="member_count">0</span>/10 Personen ausgewählt. Einfach anklicken, kein Strg/Cmd nötig.</p>' + protected_member_summary +
        '<p class="notice">Hinweis: Mitglieder mit „Nachrichten verwalten“ sind ausgenommen. IronWolf braucht im betroffenen Kanal „Nachrichten verwalten“, um Pings zu löschen. DMs können durch Privatsphäre-Einstellungen blockiert sein.</p>'
        '<button type="submit">💾 Ping-Schutz speichern</button></form><script>'
        'function filterPingChoices(boxId,query){const q=query.toLocaleLowerCase();document.querySelectorAll("#"+boxId+" .ping-choice").forEach(el=>{el.style.display=el.dataset.search.includes(q)?"flex":"none";});}'
        'function updatePingCount(boxId,countId){const box=document.getElementById(boxId);const checks=box.querySelectorAll("input[type=checkbox]");const selected=[...checks].filter(c=>c.checked);document.getElementById(countId).textContent=selected.length;checks.forEach(c=>{c.disabled=!c.checked&&selected.length>=10;});}'
        'function initPingChoices(boxId,countId){const box=document.getElementById(boxId);box.addEventListener("change",()=>updatePingCount(boxId,countId));updatePingCount(boxId,countId);}'
        'initPingChoices("role_choices","role_count");initPingChoices("member_choices","member_count");'
        '</script><p><a class="button secondary" href="/guild/' + gid + '">← Serverübersicht</a></p></section>'
    )
    return _render(guild.name + " · Ping-Schutz", body)

@app.route("/guild/<guild_id>/custom-bot/assets/<asset>")
def guild_custom_bot_asset(guild_id, asset):
    """Serve only this guild's uploaded Custom Bot images."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    if not guild_has_feature(cfg, "custom_bot") or asset not in {"avatar", "banner"}:
        abort(404)
    profile = cfg.get("custom_bot_profile", {})
    stored = profile.get(asset + "_file") if isinstance(profile, dict) else None
    if not stored:
        abort(404)
    path = Path(stored).resolve()
    root = Path(data_path("custom_bot_assets")).resolve()
    if root not in path.parents or not path.is_file():
        abort(404)
    return send_file(path, mimetype=profile.get(asset + "_mime", "application/octet-stream"), conditional=True, max_age=300)


async def _apply_custom_bot_profile(guild, profile):
    """Apply the current bot's per-server profile in one Discord API request."""
    results = []
    custom_name = str(profile.get("bot_name", "")).strip()[:32]
    description = str(profile.get("description", "")).strip()[:190]
    token = getattr(getattr(_bot, "http", None), "token", None) or os.getenv("DISCORD_TOKEN")
    premium_nickname = guild_has_feature(_guild_config(guild.id), "custom_bot")

    def image_data(asset):
        stored = profile.get(asset + "_file")
        image_url = str(profile.get(asset + "_url", "")).strip()
        if stored and Path(stored).is_file():
            raw = Path(stored).read_bytes()
            mime = profile.get(asset + "_mime", "application/octet-stream")
        elif image_url:
            with requests.get(image_url, timeout=15, stream=True, allow_redirects=True) as response:
                response.raise_for_status()
                if urlparse(response.url).scheme != "https":
                    raise ValueError(asset + " URL redirected to a non-HTTPS address")
                mime = response.headers.get("Content-Type", "").split(";")[0].lower()
                chunks = []
                total = 0
                for chunk in response.iter_content(65536):
                    total += len(chunk)
                    if total > 5 * 1024 * 1024:
                        raise ValueError(asset + " image exceeds the 5 MB limit")
                    chunks.append(chunk)
                raw = b"".join(chunks)
        else:
            return None
        if not raw or len(raw) > 5 * 1024 * 1024:
            raise ValueError(asset + " image is empty or exceeds the 5 MB limit")
        if mime not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
            raise ValueError(asset + " must be PNG, JPG, GIF or WEBP")
        return "data:{};base64,{}".format(mime, base64.b64encode(raw).decode("ascii"))

    if not token:
        results.append("Discord profile could not be updated: bot token is unavailable")
    else:
        # Send each field separately: Discord can reject one image field (especially
        # banners, whose availability varies) without preventing the other updates.
        auth_token = str(token).removeprefix("Bot ").strip()
        headers = {"Authorization": "Bot " + auth_token, "Content-Type": "application/json"}

        def patch_profile(fields):
            return requests.patch(
                DISCORD_API + "/guilds/{}/members/@me".format(guild.id),
                headers=headers,
                json=fields,
                timeout=20,
            )

        async def send_update(label, fields, confirmation):
            try:
                response = await asyncio.to_thread(patch_profile, fields)
                if response.status_code == 429:
                    try:
                        retry_after = float(response.json().get("retry_after", 0))
                    except (ValueError, TypeError, AttributeError):
                        retry_after = 0
                    results.append(
                        "{} not updated: Discord rate limit (HTTP 429); wait approximately {} seconds.".format(
                            label, max(1, int(retry_after + 0.999))
                        )
                    )
                    return
                if response.status_code >= 400:
                    detail = " ".join(response.text.split())[:350]
                    results.append("{} update failed (HTTP {}): {}".format(label, response.status_code, detail))
                    return
                try:
                    updated = response.json()
                except ValueError:
                    updated = {}
                if confirmation(updated):
                    results.append("{} updated successfully.".format(label))
                else:
                    results.append("Discord accepted the {} request but did not confirm the change.".format(label))
            except (ValueError, requests.RequestException, OSError) as exc:
                results.append("{} update failed: {}".format(label, str(exc)[:250]))

        # Nickname is only sent when the server has the custom_bot Premium feature.
        base_payload = {"bio": description or None}
        me = getattr(guild, "me", None)
        permissions = getattr(me, "guild_permissions", None)
        if premium_nickname:
            if permissions is not None and not permissions.change_nickname:
                results.append("Nickname not changed: give the bot the Change Nickname permission.")
            else:
                base_payload["nick"] = custom_name or None
        else:
            results.append("Nickname unchanged: an active Premium plan is required.")

        await send_update(
            "Server bio",
            {"bio": base_payload["bio"]},
            lambda updated: "bio" in updated,
        )
        if "nick" in base_payload:
            await send_update(
                "Nickname",
                {"nick": base_payload["nick"]},
                lambda updated: updated.get("nick") == base_payload["nick"],
            )

        for asset in ("avatar", "banner"):
            try:
                if profile.get("remove_" + asset):
                    # null clears a guild-specific image so Discord falls back to
                    # the bot's default image.
                    image_payload = {asset: None}
                else:
                    data_uri = await asyncio.to_thread(image_data, asset)
                    if data_uri is None:
                        continue
                    image_payload = {asset: data_uri}
                await send_update(
                    asset.title(),
                    image_payload,
                    lambda updated, key=asset, value=image_payload[asset]: (
                        updated.get(key) is None if value is None else bool(updated.get(key))
                    ),
                )
            except (ValueError, requests.RequestException, OSError) as exc:
                results.append("{} update failed: {}".format(asset.title(), str(exc)[:250]))

    # Keep the optional channel card as a supplemental preview, not as the actual profile.
    channel_id = str(profile.get("profile_channel_id", "")).strip()
    if channel_id:
        try:
            channel = guild.get_channel(int(channel_id))
        except (TypeError, ValueError):
            channel = None
        if channel is None or not hasattr(channel, "send"):
            results.append("profile channel not found")
        else:
            try:
                embed = discord.Embed(
                    title=custom_name or (guild.me.display_name if guild.me else "IronWolf"),
                    description=description or "Server bot profile",
                    color=discord.Color.blurple(),
                )
                embed.set_footer(text=guild.name + " · IronWolf")
                files = []
                for asset, setter in (("avatar", embed.set_thumbnail), ("banner", embed.set_image)):
                    asset_path = profile.get(asset + "_file")
                    asset_url = profile.get(asset + "_url")
                    if asset_path and Path(asset_path).is_file():
                        asset_file = discord.File(asset_path, filename=Path(asset_path).name)
                        files.append(asset_file)
                        setter(url="attachment://" + asset_file.filename)
                    elif asset_url:
                        setter(url=asset_url)
                sent = await channel.send(embed=embed, files=files)
                old_message_id = profile.get("profile_message_id")
                if old_message_id:
                    try:
                        old_message = await channel.fetch_message(int(old_message_id))
                        await old_message.delete()
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
                        pass
                profile["profile_message_id"] = str(sent.id)
                results.append("supplemental profile card published in #" + getattr(channel, "name", "channel"))
            except discord.Forbidden:
                results.append("profile card could not be published: check View Channel, Send Messages, Embed Links and Attach Files permissions")
            except discord.HTTPException as exc:
                results.append("profile card publishing failed: " + str(exc)[:180])
    return results

def _apply_custom_bot_profile_sync(guild, profile):
    """Run Discord API updates from the dashboard's Flask worker thread."""
    if _bot is None or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
        return ["bot event loop is not running; saved settings were not applied to Discord"]
    future = asyncio.run_coroutine_threadsafe(_apply_custom_bot_profile(guild, profile), _bot.loop)
    try:
        return future.result(timeout=25)
    except Exception as exc:
        future.cancel()
        return ["Discord update failed: " + type(exc).__name__ + ": " + str(exc)[:180]]


@app.route("/guild/<guild_id>/custom-bot", methods=["GET", "POST"])
def guild_custom_bot(guild_id):
    """Configure a Premium-only, per-guild bot presentation (not the global Discord bot account)."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    if not guild_has_feature(cfg, "custom_bot"):
        abort(403, "Custom Bot Profile is a Premium feature. Link an active Premium plan to this server.")
    actor = guild.get_member(int(session.get("user_id", "0")))
    if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
        abort(403, "Administrator or Manage Server permission required.")
    profile = cfg.setdefault("custom_bot_profile", {})
    if not isinstance(profile, dict):
        profile = {}
        cfg["custom_bot_profile"] = profile
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Please reload the page.")
        avatar_url = request.form.get("avatar_url", "").strip()
        banner_url = request.form.get("banner_url", "").strip()
        description = request.form.get("description", "").strip()
        bot_name = request.form.get("bot_name", "").strip()
        profile_channel_id = request.form.get("profile_channel_id", "").strip()
        if len(bot_name) > 32:
            abort(400, "Bot nickname must be 32 characters or fewer.")
        if profile_channel_id:
            selected_channel = guild.get_channel(int(profile_channel_id)) if profile_channel_id.isdigit() else None
            if selected_channel is None or not isinstance(selected_channel, discord.TextChannel):
                abort(400, "Please select a valid text channel from this server.")
        for field, value in (("avatar", avatar_url), ("banner", banner_url)):
            if value:
                parsed = urlparse(value)
                if parsed.scheme != "https" or not parsed.hostname or len(value) > 500:
                    abort(400, field.title() + " URL must be a valid HTTPS URL (maximum 500 characters).")
        if len(description) > 190:
            abort(400, "Discord server bio must be 190 characters or fewer.")
        profile_data = dict(profile)
        profile_data.update({
            "avatar_url": avatar_url,
            "banner_url": banner_url,
            "description": description,
            "bot_name": bot_name,
            "profile_channel_id": profile_channel_id,
        })
        asset_dir = Path(data_path("custom_bot_assets")) / str(guild.id)
        asset_dir.mkdir(parents=True, exist_ok=True)
        allowed_images = {
            ".png": ("image/png", lambda raw: raw.startswith(bytes.fromhex("89504e470d0a1a0a"))),
            ".jpg": ("image/jpeg", lambda raw: raw.startswith(bytes.fromhex("ffd8ff"))),
            ".jpeg": ("image/jpeg", lambda raw: raw.startswith(bytes.fromhex("ffd8ff"))),
            ".gif": ("image/gif", lambda raw: raw.startswith((b"GIF87a", b"GIF89a"))),
            ".webp": ("image/webp", lambda raw: len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"),
        }
        for asset in ("avatar", "banner"):
            uploaded = request.files.get(asset + "_file")
            if uploaded is not None and uploaded.filename:
                extension = Path(uploaded.filename).suffix.lower()
                if extension not in allowed_images:
                    abort(400, "Upload a PNG, JPG, GIF or WEBP image.")
                raw = uploaded.stream.read(5 * 1024 * 1024 + 1)
                mime, signature_ok = allowed_images[extension]
                if not raw or len(raw) > 5 * 1024 * 1024 or not signature_ok(raw):
                    abort(400, asset.title() + " image is invalid or exceeds the 5 MB limit.")
                destination = asset_dir / (asset + extension)
                for previous in asset_dir.glob(asset + ".*"):
                    if previous != destination:
                        previous.unlink(missing_ok=True)
                destination.write_bytes(raw)
                profile_data[asset + "_file"] = str(destination.resolve())
                profile_data[asset + "_mime"] = mime
                profile_data[asset + "_url"] = ""
            elif profile_data.get(asset + "_url"):
                # Switching from an uploaded image to a URL must remove the old
                # upload, otherwise the preview and Discord card keep using it.
                for previous in asset_dir.glob(asset + ".*"):
                    previous.unlink(missing_ok=True)
                profile_data.pop(asset + "_file", None)
                profile_data.pop(asset + "_mime", None)
            if request.form.get("remove_" + asset) == "on":
                for previous in asset_dir.glob(asset + ".*"):
                    previous.unlink(missing_ok=True)
                profile_data.pop(asset + "_file", None)
                profile_data.pop(asset + "_mime", None)
                profile_data[asset + "_url"] = ""
        profile_data["remove_avatar"] = request.form.get("remove_avatar") == "on"
        profile_data["remove_banner"] = request.form.get("remove_banner") == "on"
        profile_data["updated_at"] = datetime.now(timezone.utc).isoformat()
        cfg["custom_bot_profile"] = profile_data
        _save_json(data_path("config.json"), _config)
        discord_results = _apply_custom_bot_profile_sync(guild, profile_data)
        profile_data["last_discord_update"] = discord_results
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Custom Bot Profile", session.get("user_id"), "Updated server-specific bot presentation")
        return redirect(url_for("guild_custom_bot", guild_id=gid, saved="1"))
    avatar_url = str(profile.get("avatar_url", ""))
    banner_url = str(profile.get("banner_url", ""))
    avatar_file = profile.get("avatar_file") and Path(profile["avatar_file"]).is_file()
    banner_file = profile.get("banner_file") and Path(profile["banner_file"]).is_file()
    avatar_src = url_for("guild_custom_bot_asset", guild_id=gid, asset="avatar") if avatar_file else avatar_url
    banner_src = url_for("guild_custom_bot_asset", guild_id=gid, asset="banner") if banner_file else banner_url
    description = str(profile.get("description", ""))
    bot_name = str(profile.get("bot_name", ""))
    profile_channel_id = str(profile.get("profile_channel_id", ""))
    channel_options = '<option value="">Do not publish to Discord</option>' + ''.join(
        '<option value="' + str(channel.id) + '"' + (' selected' if str(channel.id) == profile_channel_id else '') + '>#' + html.escape(channel.name) + '</option>'
        for channel in guild.text_channels
    )
    success = ""
    if request.args.get("saved") == "1":
        update_notes = profile.get("last_discord_update", [])
        retry_seconds = 0
        for note in update_notes:
            match = re.search(r"wait approximately (\d+) seconds", str(note), re.IGNORECASE)
            if match:
                retry_seconds = max(retry_seconds, int(match.group(1)))
        countdown_html = ""
        if retry_seconds:
            countdown_html = (
                '<p style="margin:10px 0 0"><strong>Discord rate-limit countdown:</strong> '
                '<span id="cb-rate-countdown" data-seconds="' + str(retry_seconds) + '">'
                + str(retry_seconds) + ' seconds</span>. You can try saving again when it reaches zero.</p>'
                '<script>(function(){var el=document.getElementById("cb-rate-countdown");if(!el)return;'
                'var left=parseInt(el.getAttribute("data-seconds"),10)||0;'
                'function tick(){if(left<=0){el.textContent="0 seconds — you can try again";return;}'
                'var m=Math.floor(left/60),s=left%60;el.textContent=(m?m+" min ":"")+s+" sec";left--;'
                'window.setTimeout(tick,1000);}tick();})();</script>'
            )
        success = '<div class="notice"><strong>Profile saved.</strong><br>' + '<br>'.join(html.escape(str(note)) for note in update_notes) + countdown_html + '</div>'
    body = (
        '<style>'
        '.cb-layout{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(280px,.85fr);gap:18px;align-items:start}'
        '.cb-stack{display:grid;gap:18px}.cb-section{padding:20px}'
        '.cb-section h2{margin:0 0 6px}.cb-help{margin:0 0 16px;color:var(--muted,#9ca3af);font-size:.92rem}'
        '.cb-field{margin:0 0 16px}.cb-field:last-child{margin-bottom:0}'
        '.cb-field label{display:block;font-weight:600;margin-bottom:7px}'
        '.cb-field input[type=text],.cb-field input[type=url],.cb-field input[type=file],.cb-field select,.cb-field textarea{width:100%;box-sizing:border-box}'
        '.cb-two{display:grid;grid-template-columns:1fr 1fr;gap:14px}'
        '.cb-preview-banner{width:100%;height:150px;object-fit:cover;border-radius:12px;background:var(--surface-2,#252a34)}'
        '.cb-preview-user{display:flex;gap:14px;align-items:center;margin-top:14px}'
        '.cb-preview-avatar{width:68px;height:68px;border-radius:50%;object-fit:cover;background:#5865F2;flex:none}'
        '.cb-preview-name{font-weight:700;font-size:1.05rem}.cb-preview-bio{margin:4px 0 0;overflow-wrap:anywhere}'
        '.cb-actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:18px}'
        '.cb-status{line-height:1.55}.cb-status p{margin:5px 0}'
        '@media(max-width:760px){.cb-layout{grid-template-columns:1fr}.cb-two{grid-template-columns:1fr}}'
        '</style>'
        '<section class="card cb-section">'
        '<div style="display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap">'
        '<div><span class="pill">PREMIUM FEATURE</span><h1 style="margin:10px 0 4px">🤖 Custom Bot Profile</h1>'
        '<p class="muted" style="margin:0">Configure how IronWolf appears in ' + html.escape(guild.name) + '.</p></div>'
        '<a class="button secondary" href="/guild/' + gid + '">← Server dashboard</a></div>'
        '<div class="notice" style="margin-top:18px">These settings customize IronWolf’s server-specific Discord profile. The global bot username is not changed. The optional channel card is separate from the actual profile.</div>'
        + success +
        '</section>'
        '<form method="post" enctype="multipart/form-data">' + _csrf_field() +
        '<div class="cb-layout" style="margin-top:18px"><div class="cb-stack">'
        '<section class="card cb-section"><h2>1. Server identity</h2>'
        '<p class="cb-help">Set the nickname and the short description shown on the server profile.</p>'
        '<div class="cb-field"><label for="cb-name">Bot nickname</label><input id="cb-name" type="text" name="bot_name" maxlength="32" value="' + html.escape(bot_name, quote=True) + '" placeholder="IronWolf">'
        '<p class="cb-help" style="margin:6px 0 0">Maximum 32 characters. Leave empty to reset the nickname.</p></div>'
        '<div class="cb-field"><label for="cb-bio">Server profile bio</label><textarea id="cb-bio" name="description" maxlength="190" rows="4" placeholder="Describe this server’s IronWolf setup...">' + html.escape(description) + '</textarea>'
        '<p class="cb-help" style="margin:6px 0 0">Maximum 190 characters. Leave empty to clear the bio.</p></div>'
        '</section>'
        '<section class="card cb-section"><h2>2. Profile images</h2>'
        '<p class="cb-help">Upload an image or provide an HTTPS image URL. Supported formats: PNG, JPG, GIF and WEBP. Maximum 5 MB per image.</p>'
        '<div class="cb-two"><div class="cb-field"><label for="cb-avatar">Avatar image</label>'
        '<input id="cb-avatar" type="file" name="avatar_file" accept="image/png,image/jpeg,image/gif,image/webp">'
        '<label for="cb-avatar-url" style="margin-top:12px">Or avatar URL</label><input id="cb-avatar-url" type="url" name="avatar_url" maxlength="500" value="' + html.escape(avatar_url, quote=True) + '" placeholder="https://example.com/avatar.png">'
        + ('<label style="font-weight:400;margin-top:10px"><input type="checkbox" name="remove_avatar"> Originales Ironwolf-Profilbild wiederherstellen</label>' if avatar_file or avatar_url else '') +
        '</div><div class="cb-field"><label for="cb-banner">Banner image</label>'
        '<input id="cb-banner" type="file" name="banner_file" accept="image/png,image/jpeg,image/gif,image/webp">'
        '<label for="cb-banner-url" style="margin-top:12px">Or banner URL</label><input id="cb-banner-url" type="url" name="banner_url" maxlength="500" value="' + html.escape(banner_url, quote=True) + '" placeholder="https://example.com/banner.png">'
        + ('<label style="font-weight:400;margin-top:10px"><input type="checkbox" name="remove_banner"> Reset banner to default</label>' if banner_file or banner_url else '') +
        '</div></div></section>'
        '<section class="card cb-section"><h2>3. Optional profile card</h2>'
        '<p class="cb-help">Publish a preview embed in a channel. This does not control the actual Discord profile.</p>'
        '<div class="cb-field"><label for="cb-channel">Discord text channel</label><select id="cb-channel" name="profile_channel_id">' + channel_options + '</select></div>'
        '</section>'
        '<div class="cb-actions"><button type="submit">Save profile changes</button><a class="button secondary" href="/guild/' + gid + '/custom-bot">Reload</a></div>'
        '</div><aside class="cb-stack">'
        '<section class="card cb-section"><h2>Profile preview</h2><p class="cb-help">Preview of the currently saved profile settings.</p>'
        + ('<img class="cb-preview-banner" src="' + html.escape(banner_src, quote=True) + '" alt="Custom banner">' if banner_src else '<div class="cb-preview-banner" style="display:flex;align-items:center;justify-content:center;color:var(--muted,#9ca3af)">No custom banner</div>') +
        '<div class="cb-preview-user">'
        + ('<img class="cb-preview-avatar" src="' + html.escape(avatar_src, quote=True) + '" alt="Custom bot avatar">' if avatar_src else '<div class="cb-preview-avatar"></div>') +
        '<div style="min-width:0"><div class="cb-preview-name">' + html.escape(bot_name or (guild.me.display_name if guild.me else "IronWolf")) + '</div>'
        '<p class="cb-preview-bio">' + html.escape(description or "No custom description set.") + '</p></div></div>'
        '</section>'
        '<section class="card cb-section"><h2>Before saving</h2><div class="cb-status">'
        '<p>• Nickname changes require the bot’s <strong>Change Nickname</strong> permission.</p>'
        '<p>• Banner availability and image restrictions are controlled by Discord.</p>'
        '<p>• Reset checkboxes remove the corresponding custom image.</p>'
        '<p>• Changes are applied separately, so one failed field should not block the others.</p>'
        '</div></section>'
        '</aside></div></form>'
    )
    return _render(guild.name + " · Custom Bot Profile", body)


@app.route("/guild/<guild_id>/branding", methods=["GET", "POST"])
def guild_branding(guild_id):
    """Configure dashboard colors for this Discord server."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    color_fields = {
        "dashboard_brand_color": ("8B9DFF", "Dashboard-Akzentfarbe"),
        "dashboard_button_primary": ("438FD0", "Standard-Buttons"),
        "dashboard_button_secondary": ("26364F", "Sekundäre Buttons"),
        "dashboard_button_danger": ("B83B52", "Warn-/Lösch-Buttons"),
    }
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        changed = []
        for key, (default, label) in color_fields.items():
            value = request.form.get(key, default).strip().lstrip("#")
            if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
                abort(400, "Bitte für alle Felder gültige HEX-Farben auswählen.")
            cfg[key] = value.upper()
            changed.append(label + " #" + value.upper())
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Dashboard-Design", session.get("user_id"), "; ".join(changed))
        return redirect(url_for("guild_branding", guild_id=gid, saved="1"))
    values = {key: str(cfg.get(key, default)).strip().lstrip("#") for key, (default, _) in color_fields.items()}
    success = '<div class="notice">✅ Farben gespeichert. Die Änderungen gelten für das IronWolf-Dashboard dieses Servers.</div>' if request.args.get("saved") == "1" else ""
    fields = ''.join(
        '<div class="row"><label for="' + key + '">' + label + '</label><input id="' + key + '" name="' + key + '" type="color" value="#' + html.escape(values[key]) + '" style="width:100px;height:48px;padding:4px"></div>'
        for key, (_, label) in color_fields.items()
    )
    body = (
        '<section class="card"><span class="pill">IRONWOLF · SERVER DESIGN</span><h1>🎨 Server-Design</h1>'
        '<p class="muted">Passe die Dashboard-Akzentfarbe und die verschiedenen Button-Farben an. Die Änderungen betreffen nur die Dashboard-Oberfläche.</p>'
        + success + '<form method="post">' + _csrf_field()
        + '<section class="card"><h2>🖥️ Dashboard und Buttons</h2>' + fields
        + '<button type="submit">💾 Farben speichern</button></form></section>'
        + '<section class="card"><h2>👀 Vorschau</h2><p><button type="button">Standard-Button</button> <button type="button" class="secondary">Sekundärer Button</button> <button type="button" class="danger">Warn-Button</button></p>'
        + '<p><a class="button secondary" href="/guild/' + gid + '/messages">✉️ Embed und Discord-Buttons erstellen →</a> <a class="button secondary" href="/guild/' + gid + '">Zur Serverübersicht</a></p></section></section>'
    )
    return _render(guild.name + " · Server-Design", body)


@app.route("/guild/<guild_id>/messages", methods=["GET", "POST"])
def guild_message_builder(guild_id):
    """Compose and immediately send a bot message with link and role buttons."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    error_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        try:
            channel_id = int(request.form.get("channel_id", "0"))
        except (TypeError, ValueError):
            abort(400, "Bitte einen gültigen Kanal auswählen.")
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            abort(400, "Bitte einen Textkanal auswählen.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        bot_member = guild.me
        if bot_member is None or not channel.permissions_for(bot_member).send_messages:
            abort(403, "Der Bot darf in diesem Kanal keine Nachrichten senden.")
        content = request.form.get("message", "")  # Preserve the exact text entered by the dashboard user.
        title = request.form.get("embed_title", "")[:256]  # Preserve user-entered whitespace and line breaks.
        description = request.form.get("embed_description", "")[:4000]  # Preserve user-entered whitespace and line breaks.
        embed_color = request.form.get("embed_color", "5865F2").strip().lstrip("#")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", embed_color):
            abort(400, "Bitte eine gültige Embed-Farbe auswählen.")
        if len(content) > 2000:
            abort(400, "Die Nachricht darf höchstens 2000 Zeichen haben.")
        if not content.strip() and not title.strip() and not description.strip():
            abort(400, "Bitte gib Nachrichtentext oder Embed-Inhalt ein.")
        button_records = []
        labels = request.form.getlist("button_label")
        types = request.form.getlist("button_type")
        urls = request.form.getlist("button_url")
        role_ids = request.form.getlist("button_role")
        button_styles = request.form.getlist("button_style")
        if len(types) > 5:
            abort(400, "Pro Nachricht sind maximal 5 Buttons erlaubt.")
        for idx, kind in enumerate(types):
            label = labels[idx].strip()[:80] if idx < len(labels) else ""
            url = urls[idx].strip() if idx < len(urls) else ""
            raw_role = role_ids[idx].strip() if idx < len(role_ids) else ""
            # A row is optional unless the user has entered any of its fields.
            if not label and not url and not raw_role:
                continue
            # If only the type selector has its default value, ignore the untouched row.
            if kind == "link" and not label and not url:
                continue
            if kind == "role" and not label and not raw_role:
                continue
            if kind not in {"link", "role"}:
                abort(400, "Unbekannter Button-Typ.")
            if not label:
                if guild.id == 1561027077984227371:
                    label = "Get Role" if kind == "role" else "Open Link"
                else:
                    label = "Rolle erhalten" if kind == "role" else "Link öffnen"
            if kind == "link":
                from urllib.parse import urlparse
                parsed = urlparse(url)
                if parsed.scheme != "https" or not parsed.netloc:
                    abort(400, "Link-Buttons benötigen eine gültige HTTPS-URL.")
                button_records.append({"type": "link", "label": label, "url": url})
            elif kind == "role":
                # Eine Rollen-Zeile ohne ausgewählte Rolle ist optional:
                # Nachricht senden muss auch ganz ohne Rollen-Buttons funktionieren.
                if not raw_role:
                    continue
                role = guild.get_role(int(raw_role)) if raw_role.isdigit() else None
                if role is None or role.is_default() or role.managed:
                    abort(400, "Bitte wähle eine gültige, normale Discord-Rolle aus.")
                if bot_member is None or role >= bot_member.top_role:
                    abort(400, "Diese Rolle liegt über der höchsten Bot-Rolle. Verschiebe die Bot-Rolle in den Servereinstellungen höher.")
                if not bot_member.guild_permissions.manage_roles:
                    abort(400, "The bot needs the “Manage Roles” permission, damit Rollen-Buttons funktionieren.")
                style = button_styles[idx] if idx < len(button_styles) else "primary"
                if style not in {"primary", "secondary", "success", "danger"}:
                    abort(400, "Ungültige Button-Farbe.")
                button_records.append({"type": "role", "label": label, "role_id": role.id, "style": style})
        embed = None
        if title.strip() or description.strip():
            embed = discord.Embed(title=title or None, description=description or None, color=int(embed_color, 16))
            embed.set_footer(text="IronWolf · Created by KingSnowy")
        view = _bot.build_dashboard_message_view(guild.id, button_records) if _bot and hasattr(_bot, "build_dashboard_message_view") else None
        async def _send():
            return await channel.send(content=content or None, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        try:
            future = asyncio.run_coroutine_threadsafe(_send(), _bot.loop)
            sent = future.result(timeout=20)
        except Exception as exc:
            print(f"[DASHBOARD] Message builder send failed in guild {gid}: {type(exc).__name__}: {exc}", flush=True)
            abort(502, "Die Bot-Nachricht konnte nicht gesendet werden. Prüfe Bot-Rechte und Railway-Logs.")
        cfg.setdefault("message_panels", {})[str(sent.id)] = {
            "channel_id": channel.id,
            "buttons": button_records,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Bot-Nachricht gesendet", session.get("user_id"), f"Kanal {channel.name}; {len(button_records)} Buttons")
        return redirect(url_for("guild_message_builder", guild_id=gid, sent="1"))
    channels = ''.join(f'<option value="{ch.id}">{html.escape(ch.name)}</option>' for ch in guild.text_channels)
    roles = '<option value="">— Keine Rolle (optional) —</option>' + ''.join(f'<option value="{role.id}">{html.escape(role.name)}</option>' for role in reversed(guild.roles) if not role.is_default() and not role.managed)
    button_fields = '<div id="button-fields" class="scnx-button-list">'
    for index in range(1, 6):
        default_type = "role" if index == 1 else "link"
        hidden = "" if index == 1 else ' hidden'
        button_fields += f'<div class="scnx-button-item manual-button-row" data-button-row="{index}"{hidden}><div class="scnx-button-heading"><strong><span class="scnx-button-number">{index}</span> Button {index}</strong><button type="button" class="secondary scnx-remove-button" onclick="removeManualButton({index})">Entfernen</button></div><label>Button-Typ</label><select name="button_type" class="scnx-button-type" onchange="updateButtonType(this)"><option value="role" {"selected" if default_type == "role" else ""}>🎭 Rolle vergeben</option><option value="link" {"selected" if default_type == "link" else ""}>🔗 Link öffnen</option></select><label>Button-Text</label><input name="button_label" maxlength="80" placeholder="z. B. Jetzt verifizieren"><div class="scnx-link-fields"><label>HTTPS-Link</label><input name="button_url" type="url" placeholder="https://deine-seite.de" disabled></div><div class="scnx-role-fields"><label>Rolle auswählen (optional)</label><select name="button_role" disabled>{roles}</select></div><label>Button-Farbe</label><select name="button_style"><option value="primary">Blau</option><option value="secondary">Grau</option><option value="success">Grün</option><option value="danger">Rot</option></select></div>'
    button_fields += '</div><button type="button" id="add-button-row" class="secondary" onclick="addManualButton()">＋ Weiteren Button hinzufügen</button><p class="muted">Bis zu 5 Buttons. Rollen-Buttons sind optional und benötigen „Rollen verwalten“ für den Bot. Du kannst die Nachricht auch ganz ohne Buttons senden. Link-Buttons öffnen eine HTTPS-Seite.</p>'
    button_fields += """<style>
.scnx-builder{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(260px,.75fr);gap:18px;align-items:start}
.scnx-panel{border:1px solid var(--border-color,rgba(148,163,184,.25));border-radius:14px;padding:18px;margin:14px 0;background:var(--card-bg,rgba(127,127,127,.035))}
.scnx-panel h2,.scnx-panel h3{margin-top:0}.scnx-field-help{display:block;color:var(--muted,#94a3b8);font-size:.86rem;margin:-5px 0 12px}
.scnx-button-item{border:1px solid var(--border-color,rgba(148,163,184,.25));border-radius:12px;padding:14px;margin:12px 0}
.scnx-button-heading{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}
.scnx-button-number{display:inline-grid;place-items:center;width:27px;height:27px;border-radius:8px;background:rgba(124,58,237,.16);margin-right:6px}
.scnx-remove-button{padding:5px 10px!important;font-size:.85rem}
.scnx-preview{position:sticky;top:16px}.scnx-discord-preview{background:#313338;color:#dbdee1;border-radius:12px;padding:16px;font-family:Arial,sans-serif;overflow-wrap:anywhere}
.scnx-preview-label{font-size:.75rem;color:#949ba4;text-transform:uppercase;letter-spacing:.08em;margin-bottom:10px}
.scnx-preview-message{white-space:pre-wrap;margin-bottom:12px}.scnx-preview-embed{border-left:4px solid #5865f2;background:#2b2d31;border-radius:4px;padding:12px;margin:10px 0;min-height:54px}
.scnx-preview-title{font-weight:700;color:#fff;margin-bottom:8px}.scnx-preview-desc{white-space:pre-wrap}.scnx-preview-buttons{display:flex;gap:7px;flex-wrap:wrap;margin-top:10px}
.scnx-preview-button{background:#4e5058;color:white;border:0;border-radius:5px;padding:8px 12px;font-size:.85rem}.scnx-preview-button.link{background:#5865f2}
.scnx-send{width:100%;margin-top:12px}
@media(max-width:850px){.scnx-builder{grid-template-columns:1fr}.scnx-preview{position:static;grid-row:1}}
</style>
<script>
function updateButtonType(select){
 const row=select.closest(".manual-button-row"), isLink=select.value==="link";
 const link=row.querySelector(".scnx-link-fields"), role=row.querySelector(".scnx-role-fields");
 link.hidden=!isLink; role.hidden=isLink;
 const url=link.querySelector("input"), roleSelect=role.querySelector("select");
 url.disabled=!isLink; roleSelect.disabled=isLink;
 updateScnxPreview();
}
function addManualButton(){
 const row=[...document.querySelectorAll(".manual-button-row")].find(r=>r.hidden);
 if(!row){alert("Du kannst maximal fünf Buttons hinzufügen.");return;}
 row.hidden=false;updateButtonType(row.querySelector(".scnx-button-type"));row.scrollIntoView({behavior:"smooth",block:"center"});
}
function removeManualButton(n){
 const row=document.querySelector('[data-button-row="'+n+'"]');if(!row)return;
 row.querySelectorAll("input").forEach(i=>i.value="");row.querySelectorAll("select").forEach(s=>s.selectedIndex=0);
 row.hidden=true;updateButtonType(row.querySelector(".scnx-button-type"));updateScnxPreview();
}
function updateScnxPreview(){ const val=id=>document.getElementById(id)?.value||"";
 document.getElementById("scnx-preview-message").textContent=val("message")||"Deine Nachricht erscheint hier …";
 const title=val("embed_title"),desc=val("embed_description");
 document.getElementById("scnx-preview-embed").hidden=!(title||desc);
 document.getElementById("scnx-preview-title").textContent=title;
 document.getElementById("scnx-preview-desc").textContent=desc;
 const buttons=document.getElementById("scnx-preview-buttons");buttons.replaceChildren();
 document.querySelectorAll(".manual-button-row:not([hidden])").forEach(row=>{
  const label=row.querySelector('[name="button_label"]').value.trim();
  const type=row.querySelector('[name="button_type"]').value;
  const role=row.querySelector('[name="button_role"]');
  const text=label||(type==="role"?(role.selectedOptions[0]?.textContent&&role.value?role.selectedOptions[0].textContent:"Rolle erhalten"):"Link öffnen");
  const button=document.createElement("span");button.className="scnx-preview-button"+(type==="link"?" link":"");button.textContent=(type==="link"?"↗ ":"")+text;buttons.appendChild(button);
 });
}
document.addEventListener("DOMContentLoaded",()=>{
 document.querySelectorAll(".manual-button-row").forEach(row=>updateButtonType(row.querySelector(".scnx-button-type")));
 document.querySelectorAll("#message,#embed_title,#embed_description,.manual-button-row input,.manual-button-row select").forEach(el=>el.addEventListener("input",updateScnxPreview));
 document.querySelector(".scnx-message-builder form")?.addEventListener("submit",()=>document.querySelectorAll(".manual-button-row[hidden]").forEach(row=>row.querySelectorAll("input,select").forEach(el=>el.disabled=true)));
 updateScnxPreview();
});
</script>"""
    success = '<div class="notice">✅ Nachricht wurde vom Bot gesendet.</div>' if request.args.get("sent") == "1" else ''
    body = '<section class="card scnx-message-builder"><span class="pill">MESSAGE BUILDER</span><h1>✉️ Nachricht erstellen</h1><p class="muted">Erstelle eine Discord-Nachricht wie in einem visuellen Editor: Inhalt links bearbeiten, Vorschau rechts ansehen und am Ende direkt senden.</p>' + success + error_html + '<form method="post">' + _csrf_field() + '<div class="scnx-builder"><div><section class="scnx-panel"><h2>1. Wo soll die Nachricht hin?</h2><label for="channel_id">Discord-Kanal</label><select id="channel_id" name="channel_id" required>' + channels + '</select><small class="scnx-field-help">Wähle den Kanal, in dem der Bot die Nachricht veröffentlichen soll.</small></section><section class="scnx-panel"><h2>2. Nachricht gestalten</h2><label for="message">Nachrichtentext</label><textarea id="message" name="message" maxlength="2000" rows="4" placeholder="Schreibe hier deine Nachricht …"></textarea><small class="scnx-field-help">Normale Discord-Nachricht, maximal 2000 Zeichen.</small><h3>Embed (optional)</h3><label for="embed_title">Überschrift</label><input id="embed_title" name="embed_title" maxlength="256" placeholder="z. B. Willkommen auf dem Server!"><label for="embed_description">Description</label><textarea id="embed_description" name="embed_description" maxlength="4000" rows="5" placeholder="Erkläre hier, was Mitglieder tun sollen …"></textarea><label for="embed_color">Embed-Farbe</label><input id="embed_color" name="embed_color" type="color" value="#5865F2" style="height:48px;padding:4px"><small class="scnx-field-help">Du kannst nur normalen Text, nur einen Embed oder beides zusammen senden.</small></section><section class="scnx-panel"><h2>3. Buttons hinzufügen</h2><p class="muted">Füge nur die Buttons hinzu, die du brauchst. Wähle einen Button-Typ; unnötige Felder werden automatisch ausgeblendet.</p>' + button_fields + '</section><button class="scnx-send" type="submit">🚀 Nachricht jetzt senden</button></div><aside class="scnx-panel scnx-preview"><div class="scnx-preview-label">Live-Vorschau · Discord</div><div class="scnx-discord-preview"><div class="scnx-preview-message" id="scnx-preview-message">Deine Nachricht erscheint hier …</div><div class="scnx-preview-embed" id="scnx-preview-embed" hidden><div class="scnx-preview-title" id="scnx-preview-title"></div><div class="scnx-preview-desc" id="scnx-preview-desc"></div></div><div class="scnx-preview-buttons" id="scnx-preview-buttons"></div></div><p class="muted" style="font-size:.85rem;margin-top:12px">Die Vorschau ist eine ungefähre Darstellung. Das tatsächliche Aussehen richtet sich nach Discord.</p></aside></div></form><p><a class="button secondary" href="/guild/' + gid + '">← Serverübersicht</a></p></section>'
    return _render(guild.name + " · Bot-Nachricht", body)


@app.route("/guild/<guild_id>/server-logs", methods=["GET", "POST"])
def guild_server_logs(guild_id):
    # Keep old bookmarks working, but maintain only one logging settings UI.
    return redirect(url_for("guild_page", guild_id=guild_id, section="channels") + "#logging-settings")


@app.route("/guild/<guild_id>/command-log", methods=["GET", "POST"])
def guild_command_log(guild_id):
    """Configure command logging for selected source channels."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    channels = _guild_channels(guild)
    channel_ids = {str(cid) for cid, _ in channels}
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        output_channel = request.form.get("output_channel_id", "").strip()
        source_channels = [value for value in request.form.getlist("source_channel_ids") if value in channel_ids]
        if output_channel and output_channel not in channel_ids:
            abort(400, "Bitte wähle einen gültigen Log-Kanal.")
        if len(source_channels) > 50:
            abort(400, "Du kannst höchstens 50 überwachte Kanäle auswählen.")
        cfg["command_log_enabled"] = request.form.get("enabled") == "on"
        cfg["command_log_output_channel_id"] = int(output_channel) if output_channel.isdigit() else None
        cfg["command_log_source_channel_ids"] = [int(value) for value in source_channels]
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Command Log", session.get("user_id"),
                                f"Protokollierung {'aktiviert' if cfg['command_log_enabled'] else 'deaktiviert'}; "
                                f"{len(source_channels)} überwachte Kanäle")
        return redirect(url_for("guild_command_log", guild_id=gid, saved="1"))
    selected = {str(value) for value in cfg.get("command_log_source_channel_ids", [])}
    output_selected = str(cfg.get("command_log_output_channel_id") or "")
    channel_options = "".join(
        '<option value="' + str(cid) + '"' + (' selected' if str(cid) == output_selected else '') + '>' +
        html.escape(name) + '</option>' for cid, name in channels
    )
    source_options = "".join(
        '<option value="' + str(cid) + '"' + (' selected' if str(cid) in selected else '') + '>' +
        html.escape(name) + '</option>' for cid, name in channels
    )
    enabled = ' checked' if cfg.get("command_log_enabled", False) else ''
    notice = '<div class="notice">Einstellungen gespeichert.</div>' if request.args.get("saved") == "1" else ''
    body = (
        '<section class="card"><h1>⌘ Command Log</h1>'
        '<p class="muted">Protokolliert IronWolf-Befehle, die in den ausgewählten Textkanälen ausgeführt werden. '
        'Der Log-Eintrag enthält Benutzer, Befehl, Ursprungskanal und Zeit – keine Befehlsargumente.</p>'
        + notice +
        '<form method="post">' + _csrf_field() +
        '<div class="row"><strong>Command Log aktivieren</strong><div class="check">'
        '<input type="checkbox" id="command-log-enabled" name="enabled"' + enabled + '>'
        '<label for="command-log-enabled">Enabled</label></div></div>'
        '<label for="command-log-output">Log-Kanal</label>'
        '<select id="command-log-output" name="output_channel_id"><option value="">— Log-Kanal auswählen —</option>'
        + channel_options + '</select>'
        '<label for="command-log-sources">Überwachte Kanäle (Mehrfachauswahl mit Strg/Cmd)</label>'
        '<select id="command-log-sources" name="source_channel_ids" multiple size="12" style="min-height:220px">'
        + source_options + '</select>'
        '<p class="muted">Wähle einen oder mehrere Kanäle. Befehle außerhalb dieser Kanäle werden nicht protokolliert. '
        'Der Log-Kanal sollte nicht selbst als Quellkanal ausgewählt werden.</p>'
        '<button type="submit">Command Log speichern</button> '
        '<a class="button secondary" href="/guild/' + gid + '">Zur Serverübersicht</a></form></section>'
    )
    return _render(guild.name + " · Command Log", body)


@app.route("/guild/<guild_id>/audit-log", methods=["GET"])
def guild_audit_log(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    entries = list(reversed(cfg.get("dashboard_audit_log", [])))
    body = '<section class="card"><h1>📜 Dashboard-Audit-Log</h1><p class="muted">Die letzten 200 gespeicherten Dashboard-Änderungen.</p><a class="button secondary" href="/guild/' + str(guild.id) + '">← Serverübersicht</a>'
    if not entries:
        body += '<p>Noch keine protokollierten Änderungen. Änderungen ab diesem Update werden gespeichert.</p>'
    for item in entries[:100]:
        timestamp = html.escape(str(item.get("timestamp", ""))[:19].replace("T", " "))
        actor = html.escape(str(item.get("actor_id", "unknown")))
        action = html.escape(str(item.get("action", "Änderung")))
        details = html.escape(str(item.get("details", "")))
        body += '<div class="row"><div><strong>' + action + '</strong><br><small>' + timestamp + ' UTC · Discord-ID ' + actor + '</small><br><small>' + details + '</small></div></div>'
    body += '</section>'
    return _render(guild.name + " · Audit-Log", body)


@app.route("/guild/<guild_id>/health", methods=["GET"])
def guild_health_center(guild_id):
    """Show actionable runtime and permission diagnostics for a server admin."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response

    ready = bool(_bot and _bot.is_ready())
    latency = getattr(_bot, "latency", None)
    latency_ms = round(latency * 1000) if isinstance(latency, (int, float)) and latency >= 0 else None
    me = getattr(guild, "me", None)
    perms = getattr(me, "guild_permissions", None)
    checks = [
        ("Bot-Verbindung", ready, "Der Bot ist bereit und mit Discord verbunden." if ready else "Der Bot ist noch nicht bereit oder offline."),
        ("Kanäle verwalten", bool(getattr(perms, "manage_channels", False)), "Für automatische Kanal-Setups erforderlich."),
        ("Rollen verwalten", bool(getattr(perms, "manage_roles", False)), "Für Rollen-Erstellung und Rollen-Zuweisung erforderlich."),
        ("Nachrichten senden", bool(getattr(perms, "send_messages", False)), "Für Meldungen und Panel-Nachrichten erforderlich."),
        ("Nachrichten einbetten", bool(getattr(perms, "embed_links", False)), "Für formatierte Panels und Ausweis-Einbettungen hilfreich."),
        ("Mitglieder anzeigen", bool(getattr(perms, "view_guild_insights", False) or getattr(perms, "view_audit_log", False)), "Audit-Log-Rechte sind separat; dieser Check zeigt nur zusätzliche Verwaltungsrechte an."),
    ]
    rows = ""
    for label, ok, detail in checks:
        status = "OK" if ok else "PRÜFEN"
        color = "#3fbf91" if ok else "#e6a23c"
        rows += (
            '<div class="row"><div><strong>' + html.escape(label) + '</strong><br><small>'
            + html.escape(detail) + '</small></div><span class="pill" style="color:' + color
            + ';border-color:' + color + '">' + status + '</span></div>'
        )
    ping = (str(latency_ms) + " ms") if latency_ms is not None else "Nicht verfügbar"
    guild_count = len(getattr(_bot, "guilds", [])) if _bot else 0
    command_count = len(_command_records(guild.id))
    module_count = len(_module_records(guild.id))
    body = (
        '<section class="card"><span class="pill">SYSTEMDIAGNOSE</span><h1>🩺 Systemzustand</h1>'
        '<p class="muted">Prüft den aktuellen Bot-Prozess und die wichtigsten Berechtigungen auf diesem Server. '
        'Die Diagnose führt keine Änderungen durch.</p><div class="grid">'
        '<div class="notice"><small>Discord-Latenz</small><h2>' + html.escape(ping) + '</h2></div>'
        '<div class="notice"><small>Server des Bots</small><h2>' + str(guild_count) + '</h2></div>'
        '<div class="notice"><small>Befehle erkannt</small><h2>' + str(command_count) + '</h2></div>'
        '<div class="notice"><small>Module erkannt</small><h2>' + str(module_count) + '</h2></div>'
        '</div><h2>Verbindungs- und Berechtigungschecks</h2>' + rows
        + '<p class="muted">Hinweis: Discord-Berechtigungen können durch Kanal-Overrides eingeschränkt sein. '
        'Diese Übersicht ersetzt keinen Test in jedem einzelnen Kanal.</p>'
        '<p><a class="button secondary" href="/guild/' + str(guild.id) + '/health">Diagnose aktualisieren</a> '
        '<a class="button secondary" href="/guild/' + str(guild.id) + '/stats">Statistiken →</a></p></section>'
    )
    return _render(guild.name + " · Systemzustand", body)



@app.route("/guild/<guild_id>/server-backups", methods=["GET", "POST"])
def guild_server_backups(guild_id):
    """Per-server backup-code management for users with Manage Server access."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    from server_backup_manager import create_backup, list_backups, delete_backup

    cfg = _guild_config(guild.id)
    premium = guild_has_feature(cfg, "ticket")
    limit = 10 if premium else 5
    notice = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Please reload the page.")
        action = request.form.get("action", "")
        code = request.form.get("backup_code", "").strip().upper()
        if action == "create":
            try:
                new_code = asyncio.run_coroutine_threadsafe(
                    create_backup(guild, cfg, limit=limit, automatic=False), _bot.loop
                ).result(timeout=240)
            except ValueError as exc:
                abort(400, str(exc))
            except Exception as exc:
                print(f"[SERVER BACKUP] Dashboard create failed for guild {guild.id}: {type(exc).__name__}: {exc}", flush=True)
                abort(500, "Could not create the backup. Check bot permissions and logs.")
            notice = "New backup code: " + html.escape(str(new_code))
            _audit_dashboard_change(guild.id, "Server backup code created", session.get("user_id"), "Code " + str(new_code))
        elif action == "delete":
            if not code or not delete_backup(code, guild_id=guild.id):
                abort(404, "Backup code for this server was not found.")
            notice = "Backup code " + html.escape(code) + " was deleted. The slot is now free."
            _audit_dashboard_change(guild.id, "Server backup code deleted", session.get("user_id"), "Code " + code)
        elif action == "toggle_auto":
            enabled = request.form.get("auto_enabled") == "on"
            if enabled and not premium:
                abort(403, "Automatic server backups require Premium.")
            cfg["server_backup_auto_enabled"] = bool(enabled)
            _save_json(data_path("config.json"), _config)
            notice = ("Automatic backups are enabled. A new code will be created every 6 hours."
                      if enabled else "Automatic backups are disabled.")
            _audit_dashboard_change(guild.id, "Automatic server backups changed", session.get("user_id"), str(enabled))
        else:
            abort(400, "Unknown backup action.")
        cfg = _guild_config(guild.id)

    records = list_backups(guild.id)
    # Premium servers automatically purge redeemed/expired codes; Free servers keep
    # them visible so an administrator can delete them manually.
    if premium:
        for expired in records:
            if expired.get("used_at"):
                delete_backup(expired.get("code"), guild_id=guild.id)
        records = list_backups(guild.id)
    auto_enabled = bool(premium and cfg.get("server_backup_auto_enabled", False))
    rows = ""
    for item in records:
        code = html.escape(str(item.get("code", "")))
        created = html.escape(str(item.get("created_at", "")[:19].replace("T", " ")))
        kind = "Automatic" if item.get("automatic") else "Manual"
        expired = bool(item.get("used_at"))
        status = '<br><strong style="color:#d97706">Expired · already redeemed</strong>' if expired else ''
        used_target = html.escape(str(item.get("used_in_guild_name") or item.get("used_in_guild_id") or "unknown server"))
        if expired and item.get("used_at"):
            status += '<br><small>Redeemed in: ' + used_target + '</small>'
        rows += (
            '<div class="row" style="align-items:flex-start"><div style="min-width:0;flex:1">'
            '<strong><code>' + code + '</code></strong> · ' + kind + status + '<br>'
            '<small>' + created + ' UTC · ' + str(item.get("channel_count", 0)) + ' channels · '
            + str(item.get("role_count", 0)) + ' roles · ' + str(item.get("member_count", 0))
            + ' members</small></div>'
            + '<form method="post" style="margin:0">' + _csrf_field()
            + '<input type="hidden" name="action" value="delete">'
            + '<input type="hidden" name="backup_code" value="' + code + '">'
            + '<button type="submit" class="danger secondary">Delete code</button></form></div>'
        )
    if not rows:
        rows = '<p class="muted">This server has no backup codes yet. Start with 0 of ' + str(limit) + ' codes.</p>'
    notice_html = '<div class="notice">' + notice + '</div>' if notice else ""
    auto_section = ""
    if premium:
        auto_section = (
            '<section class="notice"><h2>⏱️ Automatic Backups</h2>'
            '<p>When enabled, IronWolf creates a new backup code every 6 hours. '
            'When the limit is reached, the oldest code for this server is automatically replaced.</p>'
            '<form method="post">' + _csrf_field()
            + '<input type="hidden" name="action" value="toggle_auto">'
            + '<label><input type="checkbox" name="auto_enabled"'
            + (' checked' if auto_enabled else '') + '> Automatic Backups aktivieren</label>'
            '<button type="submit">Save settings</button></form></section>'
        )
    else:
        auto_section = '<section class="notice"><h2>⏱️ Automatic Backups</h2><p>Available with Premium only. Free servers can create backup codes manually.</p></section>'
    body = (
        '<section class="card"><h1>🗄️ Server Backups</h1>'
        '<p>Backup codes for <strong>' + html.escape(guild.name) + '</strong>. Only members with Manage Server or Administrator permissions can view this server’s codes.</p>'
        + notice_html
        + '<div class="grid"><div class="notice"><small>Maximum codes</small><h2>' + str(limit) + '</h2><small>'
        + ('Premium' if premium else 'Free') + '</small></div>'
        '<div class="notice"><small>Used slots</small><h2>' + str(len(records)) + ' / ' + str(limit) + '</h2><small>This server only</small></div></div>'
        + '<form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="create">'
        + '<button type="submit">＋ Create backup code</button></form>'
        + auto_section
        + '<h2>Backup codes for this server</h2>' + rows
        + '<p class="muted">Backup codes can only be created and deleted here in the dashboard. After a successful <code>/serverbackup</code> redemption, the code is marked as expired. Free servers delete expired codes manually; Premium servers have expired codes removed automatically.</p>'
        + '<section class="notice"><h2>How to use Server Backups</h2>'
        + '<ol><li>Click <strong>Create backup code</strong> to save the current server structure and settings.</li>'
        + '<li>Keep the generated code safe. Each code belongs to this server and is visible only to its server managers.</li>'
        + '<li>On the destination Discord server, run <code>/serverbackup</code> and enter the code. You need Manage Server or Administrator permission.</li>'
        + '<li>Review the restoration log after the process finishes. Some Discord items may require additional permissions or manual setup.</li></ol>'
        + '<h3>Bot eligibility</h3><p>Only bots that had already been in the source server for at least 30 days when the backup code was created are listed for re-inviting. Newer bots, or bots with no recorded join date, are excluded. Discord requires an authorized user to confirm each bot invitation; IronWolf cannot add other bots automatically.</p>'
        + '<h3>Backup limits</h3><p>Free servers can keep up to 5 codes. Premium servers can keep up to 10 codes. Premium automatic backups run every 6 hours when enabled; when the limit is reached, the oldest code is replaced.</p></section>'
        + '<p><a class="button secondary" href="/guild/' + str(guild.id) + '">Back to server overview</a></p></section>'
    )
    return _render(guild.name + " · Server Backups", body)


@app.route("/guild/<guild_id>/backup", methods=["GET", "POST"])
def guild_config_backup(guild_id):
    """Legacy configuration export, restricted to the same web-admin-only access."""
    login = _require_login()
    if login:
        return login
    if str(session.get("user_id", "")) != str(PREMIUM_ADMIN_ID):
        abort(403, "Backup-Funktionen sind ausschließlich für IronWolf-Web-Admins freigeschaltet.")
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Zum Wiederherstellen brauchst du Administrator- oder Server-verwalten-Rechte.")
        if request.form.get("confirm_restore", "").strip().upper() not in {"RESTORE", "WIEDERHERSTELLEN"}:
            abort(400, "Gib WIEDERHERSTELLEN ein, um den Import ausdrücklich zu bestätigen.")
        uploaded = request.files.get("backup_file")
        if uploaded is None or not uploaded.filename:
            abort(400, "Bitte wähle eine zuvor exportierte JSON-Sicherungsdatei.")
        if not uploaded.filename.lower().endswith(".json"):
            abort(400, "Es sind nur JSON-Sicherungsdateien erlaubt.")
        raw = uploaded.stream.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            abort(413, "Die Sicherungsdatei darf höchstens 2 MB groß sein.")
        try:
            backup = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            abort(400, "Die Datei enthält kein gültiges UTF-8-JSON.")
        if not isinstance(backup, dict):
            abort(400, "Die Sicherung muss ein JSON-Objekt für einen einzelnen Server enthalten.")
        # Preserve the server ID boundary and avoid replacing the whole global config.
        forbidden = {"dashboard_audit_log"}
        backup = {str(k): v for k, v in backup.items() if isinstance(k, str) and k not in forbidden}
        if not backup:
            abort(400, "Die Sicherungsdatei enthält keine wiederherstellbaren Einstellungen.")
        # Create a recovery snapshot before replacing anything, so a bad import
        # can be reversed without relying on an older manual download.
        recovery_dir = data_path("backups")
        recovery_dir.mkdir(parents=True, exist_ok=True)
        recovery_path = recovery_dir / ("guild-" + str(guild.id) + "-before-restore-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".json")
        try:
            recovery_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"[DASHBOARD] Could not create pre-restore backup for guild {guild.id}: {type(exc).__name__}: {exc}", flush=True)
            abort(500, "Sicherheits-Backup fehlgeschlagen. Die bestehende Konfiguration wurde nicht verändert.")
        _config[str(guild.id)] = backup
        try:
            _save_json(data_path("config.json"), _config)
        except Exception:
            # Restore the in-memory value if persistence failed.
            _config[str(guild.id)] = cfg
            raise
        _audit_dashboard_change(guild.id, "Konfiguration wiederhergestellt", session.get("user_id"), "JSON-Import; vorherige Konfiguration automatisch gesichert als " + recovery_path.name)
        return redirect(url_for("guild_config_backup", guild_id=guild.id))

    if request.args.get("download") == "1":
        payload = json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
        response = make_response(payload)
        response.headers["Content-Type"] = "application/json; charset=utf-8"
        response.headers["Content-Disposition"] = 'attachment; filename="ironwolf-server-' + str(guild.id) + '-backup.json"'
        response.headers["Cache-Control"] = "no-store"
        return response

    body = (
        '<section class="card"><span class="pill">VERWALTUNG & SICHERUNG</span><h1>🗄️ Konfigurations-Backup</h1>'
        '<p>Exportiere die Einstellungen dieses Servers oder stelle sie aus einer JSON-Sicherung wieder her. '
        'Die Wiederherstellung ersetzt die aktuelle Konfiguration dieses Servers; lade vorher bei Bedarf eine Sicherung herunter.</p>'
        '<p><a class="button" href="/guild/' + str(guild.id) + '/backup?download=1">⬇️ Backup herunterladen</a></p>'
        '<h2>Backup wiederherstellen</h2><form method="post" enctype="multipart/form-data">' + _csrf_field()
        + '<label for="backup_file">JSON-Sicherungsdatei</label><input id="backup_file" name="backup_file" type="file" accept=".json,application/json" required>'
        + '<label for="confirm_restore">Confirmation (RESTORE)</label><input id="confirm_restore" name="confirm_restore" required maxlength="30" autocomplete="off">'
        + '<p class="notice">Achtung: Die aktuelle Serverkonfiguration wird ersetzt. Das globale Konfigurations- und Audit-Log anderer Server bleibt erhalten.</p>'
        + '<button type="submit" class="danger">Sicherung wiederherstellen</button></form>'
        '<p><a class="button secondary" href="/guild/' + str(guild.id) + '/audit-log">Audit-Log öffnen →</a> '
        '<a class="button secondary" href="/guild/' + str(guild.id) + '">Zur Serververwaltung</a></p></section>'
    )
    return _render(guild.name + " · Konfigurations-Backup", body)


@app.route("/guild/<guild_id>/server-statistics", methods=["GET", "POST"])
def guild_server_statistics(guild_id):
    """Configure separate voice channels for live server statistics."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    stats_types = [
        ("members", "👥 Mitglieder (ohne Bots)", "👥・Mitglieder: {count}", lambda: sum(1 for member in guild.members if not member.bot)),
        ("bots", "🤖 Bots", "🤖・Bots: {count}", lambda: sum(1 for member in guild.members if member.bot)),
        ("boosters", "🚀 Booster", "🚀・Booster: {count}", lambda: int(guild.premium_subscription_count or 0)),
        ("roles", "🎭 Rollen", "🎭・Rollen: {count}", lambda: len(guild.roles)),
        ("text_channels", "💬 Textkanäle", "💬・Textkanäle: {count}", lambda: len(guild.text_channels)),
        ("voice_channels", "🔊 Sprachkanäle", "🔊・Sprachkanäle: {count}", lambda: len(guild.voice_channels)),
    ]
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        selected = {}
        valid_ids = {str(channel.id) for channel in guild.voice_channels}
        used_ids = []
        for key, _label, _template, _counter in stats_types:
            raw = request.form.get("stat_" + key, "").strip()
            if raw and raw not in valid_ids:
                abort(400, "Bitte für jede Statistik einen gültigen Sprachkanal auswählen.")
            if raw:
                used_ids.append(raw)
            selected[key] = int(raw) if raw else None
        if len(used_ids) != len(set(used_ids)):
            abort(400, "Jede Statistik benötigt einen eigenen Sprachkanal. Bitte doppelte Auswahl korrigieren.")
        cfg["server_statistics_channels"] = selected
        # Remove the old per-role channel configuration; Roles is one total counter.
        cfg.pop("server_statistics_role_channels", None)
        # Clear the legacy single-channel setting so the old worker cannot overwrite a channel.
        cfg.pop("server_statistics_channel", None)
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Server-Statistik", session.get("user_id"),
                                "Statistikkanäle gespeichert: " + ", ".join(key for key, value in selected.items() if value))
        return redirect(url_for("guild_server_statistics", guild_id=gid, saved="1"))
    saved = cfg.get("server_statistics_channels", {})
    if not isinstance(saved, dict):
        saved = {}
    # Migrate a previous single statistics channel to the member counter by default.
    legacy = cfg.get("server_statistics_channel")
    if legacy and not saved.get("members"):
        saved = dict(saved)
        saved["members"] = legacy
    voice_channels_sorted = sorted(guild.voice_channels, key=lambda item: item.position)

    def channel_options(current):
        options = ['<option value="">— Nicht verwenden —</option>']
        for channel in voice_channels_sorted:
            mark = " selected" if str(channel.id) == str(current or "") else ""
            options.append(f'<option value="{channel.id}"{mark}>{html.escape(channel.name)}</option>')
        return ''.join(options)

    options_by_type = {}
    for key, _label, _template, _counter in stats_types:
        options_by_type[key] = channel_options(saved.get(key))
    rows = []
    for key, label, template, counter in stats_types:
        channel_id = saved.get(key) or (legacy if key == "members" else None)
        channel = guild.get_channel(int(channel_id)) if str(channel_id or "").isdigit() else None
        current_preview = template.format(count=counter()) if channel else "Nicht aktiviert"
        rows.append(
            '<div class="stat-setting" style="padding:12px 0;border-bottom:1px solid var(--border)">'
            + '<label>' + html.escape(label) + '</label>'
            + '<select name="stat_' + key + '">' + options_by_type[key] + '</select>'
            + '<small class="muted">Vorschau: ' + html.escape(current_preview) + '</small></div>'
        )
    body = (
        '<section class="card"><h1>📊 Server-Statistik</h1>'
        '<p class="muted">Wähle für jede Statistik einen eigenen Sprachkanal oder „Nicht verwenden“. Die Statistik „Rollen“ zählt alle aktuell auf diesem Discord-Server vorhandenen Rollen zusammen. Mitglieder zählt nur menschliche Accounts; Bots und Booster werden separat gezählt. Die Namen werden etwa alle fünf Minuten aktualisiert.</p>'
        + ('<p class="pill">Einstellungen gespeichert</p>' if request.args.get("saved") == "1" else '')
        + '<form method="post">' + _csrf_field() + ''.join(rows)
        + '<button type="submit">Statistikkanäle speichern</button></form>'
        + '<h2>Beispiele</h2><p><code>👥・Mitglieder: 1250</code></p>'
        + '<p><code>🤖・Bots: 18</code></p><p><code>🚀・Booster: 24</code></p>'
        + '<p class="muted">Der Bot benötigt „Kanäle verwalten“. Die Mitglieder- und Bot-Zahlen richten sich nach den Mitgliederdaten, die Discord dem Bot bereitstellt.</p>'
        + '<p><a class="button secondary" href="/guild/' + gid + '">← Zur Serverübersicht</a></p></section>'
    )
    return _render(guild.name + " · Server-Statistik", body)


@app.route("/guild/<guild_id>/stats", methods=["GET"])
def guild_live_stats(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    commands = _command_records(guild.id)
    modules = _module_records(guild.id)
    stats_root = getattr(_bot, "dashboard_data", {}).get("stats", {}).get(str(guild.id), {})
    message_total = sum(max(0, int(item.get("messages", 0) or 0)) for item in stats_root.values() if isinstance(item, dict))
    voice_seconds = sum(max(0, int(item.get("voice_seconds", 0) or 0)) for item in stats_root.values() if isinstance(item, dict))
    active_users = sum(1 for item in stats_root.values() if isinstance(item, dict) and item.get("last_activity_at"))
    body = (
        '<section class="card"><h1>📊 Live-Statistiken</h1><p class="muted">Werte aus dem aktuellen Bot-Prozess; Aktualisierung beim Neuladen.</p>'
        '<div class="grid"><div class="notice"><small>Mitglieder (Discord-Cache)</small><h2>' + str(guild.member_count or len(guild.members)) + '</h2></div>'
        '<div class="notice"><small>Textkanäle</small><h2>' + str(len(guild.text_channels)) + '</h2></div>'
        '<div class="notice"><small>Rollen</small><h2>' + str(len(guild.roles)) + '</h2></div>'
        '<div class="notice"><small>Enablede Befehle</small><h2>' + str(sum(1 for item in commands if item["enabled"])) + '</h2></div>'
        '<div class="notice"><small>Erkannte Module</small><h2>' + str(len(modules)) + '</h2></div>'
        '<div class="notice"><small>Erfasste Nachrichten</small><h2>' + str(message_total) + '</h2></div>'
        '<div class="notice"><small>Mitglieder mit Enableditätsdaten</small><h2>' + str(active_users) + '</h2></div>'
        '<div class="notice"><small>Erfasste Voice-Zeit</small><h2>' + str(voice_seconds // 3600) + ' Std.</h2></div></div>'
        '<p class="muted">Enableditätswerte stammen aus gespeicherten Bot-Statistiken und sind keine Echtzeit-Zeitreihe.</p><a class="button secondary" href="/guild/' + str(guild.id) + '">← Serverübersicht</a></section>'
    )
    return _render(guild.name + " · Live-Statistiken", body)

@app.route("/guild/<guild_id>/isle-roster", methods=["GET"])
def guild_isle_roster(guild_id):
    """Show the selected guild's currently signed-in The Isle players."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    dashboard_data = getattr(_bot, "dashboard_data", {})
    registrations_root = dashboard_data.get("registrations", {}) if isinstance(dashboard_data, dict) else {}
    records = registrations_root.get(str(guild.id), {}) if isinstance(registrations_root, dict) else {}
    rows = []
    if isinstance(records, dict):
        for user_id, record in records.items():
            if not isinstance(record, dict):
                continue
            dinosaur = record.get("dinosaur")
            location = record.get("location")
            skin = record.get("skin", "")
            pack = record.get("pack", "")
            if not isinstance(dinosaur, str) or not dinosaur.strip() or not isinstance(location, str) or not location.strip():
                continue
            member = guild.get_member(int(user_id)) if str(user_id).isdigit() else None
            player_name = member.display_name if member else ("Discord-ID " + str(user_id))
            signed_at = str(record.get("signed_in_at", ""))
            try:
                parsed = datetime.fromisoformat(signed_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                signed_label = parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            except (TypeError, ValueError):
                signed_label = "Unbekannt"
            rows.append(
                "<tr><td>" + html.escape(player_name) + "</td><td>" + html.escape(dinosaur.strip()) +
                "</td><td>" + html.escape(skin.strip() if isinstance(skin, str) else "") +
                "</td><td>" + html.escape(pack.strip() if isinstance(pack, str) and pack.strip() else "Solo") +
                "</td><td>" + html.escape(location.strip()) + "</td><td>" + html.escape(signed_label) + "</td></tr>"
            )
    rows.sort(key=lambda row: row.casefold())
    table = (
        '<div style="overflow-x:auto"><table><thead><tr><th>Spieler</th><th>Dinosaurier</th><th>Skin</th><th>Pack / Rudel</th><th>Standort</th><th>Angemeldet seit</th></tr></thead><tbody>'
        + ("".join(rows) if rows else '<tr><td colspan="6">Aktuell sind keine gültigen Spieler-Anmeldungen gespeichert.</td></tr>')
        + '</tbody></table></div>'
    )
    body = (
        '<section class="card"><span class="pill">THE ISLE · LIVE ROSTER</span><h1>🦖 Spieler-Anmeldungen</h1>'
        '<p class="muted">Aktuell gespeicherte Anmeldungen dieses Servers. Die Liste wird beim Neuladen aktualisiert.</p>'
        '<div class="notice"><strong>' + str(len(rows)) + '</strong> aktive Anmeldung(en)</div>'
        + table + '<p class="muted">Die Übersicht zeigt nur gültige Datensätze. Für aktuelle Namen muss der Spieler im Discord-Cache verfügbar sein.</p>'
        + '<a class="button secondary" href="/guild/' + str(guild.id) + '">← Serverübersicht</a></section>'
    )
    return _render(guild.name + " · The Isle Spieler", body)


@app.route("/admin/premium-servers", methods=["GET", "POST"])
def dashboard_premium_servers_admin():
    login = _require_login()
    if login:
        return login
    user_id = str(session.get("user_id", ""))
    # Hard allowlist: only this Discord account may manage manual server Premium grants.
    if user_id != "1493110334280564807":
        abort(403, "Nur der autorisierte Dashboard-Besitzer darf Premium-Server freischalten.")
    premium_file = data_path("premium_guilds.json")
    try:
        stored = json.loads(premium_file.read_text(encoding="utf-8"))
        selected = {str(x) for x in stored if str(x).isdigit()} if isinstance(stored, list) else set()
    except (OSError, json.JSONDecodeError):
        selected = set()
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen.")
        submitted = {x for x in request.form.getlist("guild_ids") if x.isdigit() and _bot.get_guild(int(x))}
        temp = premium_file.with_suffix(".tmp")
        temp.write_text(json.dumps(sorted(submitted), indent=2), encoding="utf-8")
        os.replace(temp, premium_file)
        for server in _bot.guilds:
            cfg = _guild_config(server.id)
            if str(server.id) in submitted:
                cfg["premium_server_override"] = "premium"
            else:
                cfg.pop("premium_server_override", None)
        _save_json(data_path("config.json"), _config)
        return redirect(url_for("dashboard_premium_servers_admin"))
    rows = []
    for guild in sorted(_bot.guilds, key=lambda g: g.name.lower()):
        checked = " checked" if str(guild.id) in selected else ""
        rows.append(f'<label style="display:flex;gap:12px;align-items:center;padding:12px 0;border-bottom:1px solid var(--border)"><input type="checkbox" name="guild_ids" value="{guild.id}"{checked}><span><strong>{html.escape(guild.name)}</strong><br><small>Server-ID: {guild.id}</small></span></label>')
    body = '<section class="card"><span class="pill">OWNER ONLY</span><h1>Premium-Server freischalten</h1><p class="muted">Nur konfigurierte Dashboard-Administratoren sehen diese Seite. Markiere die Server, die manuell Premium erhalten sollen.</p><form method="post">' + _csrf_field() + ''.join(rows) + '<button type="submit">Premium-Server speichern</button></form><p><a href="/">Zur Übersicht</a></p></section>'
    return _render("Owner · Premium-Server", body)


@app.route("/guild/<guild_id>/shifts", methods=["GET", "POST"])
def guild_shifts(guild_id):
    """Dashboard management for Discord shift panels and live shift state."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    actor = guild.get_member(int(session.get("user_id", "0")))
    if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
        abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")

    state_file = data_path("shift_tracker.json")
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {"guilds": {}}
    except (OSError, json.JSONDecodeError):
        state = {"guilds": {}}
    guild_data = state.setdefault("guilds", {}).setdefault(gid, {"panels": {}, "shifts": {}})
    guild_data.setdefault("panels", {})
    guild_data.setdefault("shifts", {})

    def save_shift_state():
        state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, state_file)
        shift_module = sys.modules.get("shift_tracker")
        if shift_module is not None:
            shift_module.STATE = state

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        action = request.form.get("action", "")
        if action == "create":
            name = request.form.get("name", "").strip()
            channel_id = request.form.get("channel_id", "").strip()
            log_channel_id = request.form.get("log_channel_id", "").strip()
            try:
                pause_minutes = int(request.form.get("pause_minutes", "15"))
                warning_delay_minutes = int(request.form.get("warning_delay_minutes", "5"))
            except ValueError:
                abort(400, "Ungültige Zeitangabe.")
            if not 2 <= len(name) <= 50 or not 1 <= pause_minutes <= 480 or not 1 <= warning_delay_minutes <= 60:
                abort(400, "Name muss 2–50 Zeichen lang sein; Pause 1–480 Minuten; Verwarnungsfrist 1–60 Minuten.")
            channel = guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
            log_channel = guild.get_channel(int(log_channel_id)) if log_channel_id.isdigit() else None
            if not isinstance(channel, discord.TextChannel) or not isinstance(log_channel, discord.TextChannel):
                abort(400, "Bitte gültige Textkanäle für Panel und Protokoll auswählen.")
            limit = 5
            if len(guild_data["panels"]) >= limit:
                abort(403, f"Das {('Premium' if premium else 'Free')}-Limit von {limit} Schicht-Panels ist erreicht.")
            cog = _bot.get_cog("ShiftTracker") if _bot else None
            if cog is None:
                abort(503, "Das Schicht-Modul ist noch nicht geladen. Bitte versuche es später erneut.")
            panel_id = secrets.token_hex(4)
            panel = {
                "name": name, "log_channel_id": log_channel.id,
                "panel_channel_id": channel.id, "default_pause_minutes": pause_minutes,
                "warning_delay_minutes": warning_delay_minutes,
                "pause_reminder_message": (request.form.get("pause_reminder_message", "").strip() or "⏰ Deine Pause ist vorbei. Bist du wieder einsatzbereit? Bitte bestätige mit „Ja“. Wenn du nicht innerhalb von {warning_minutes} Minuten reagierst, erhältst du automatisch eine Verwarnung.")[:1500],
                "warnings_enabled": request.form.get("warnings_enabled") == "on",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            async def publish_shift_panel():
                if not channel.permissions_for(guild.me).send_messages or not channel.permissions_for(guild.me).embed_links:
                    raise PermissionError("IronWolf benötigt im Panel-Kanal „Nachrichten senden“ und „Links einbetten“.")
                embed = discord.Embed(
                    title=f"🐺 IronWolf · {name}",
                    description="Klicke auf **Dienst beginnen**, um deine Schicht zu starten. Die Verwarnungsfrist wird von der Administration im Dashboard festgelegt.",
                    color=discord.Color.blurple(),
                )
                embed.add_field(name="Standard-Pause", value=f"{pause_minutes} Minuten", inline=True)
                embed.add_field(name="Verwarnung nach", value=f"{warning_delay_minutes} Minuten", inline=True)
                embed.add_field(name="Warnungen bei Nein", value="Aktiv" if panel["warnings_enabled"] else "Deaktiviert", inline=True)
                message = await channel.send(embed=embed, view=__import__("shift_tracker").ShiftPanelView(cog, panel_id))
                return message.id
            try:
                message_id = asyncio.run_coroutine_threadsafe(publish_shift_panel(), _bot.loop).result(timeout=25)
            except Exception as exc:
                abort(502, "Panel konnte nicht veröffentlicht werden: " + str(exc)[:250])
            panel["panel_message_id"] = message_id
            guild_data["panels"][panel_id] = panel
            save_shift_state()
            _audit_dashboard_change(guild.id, "Schichtverwaltung", session.get("user_id"), f"Schicht-Panel {name} erstellt")
            return redirect(url_for("guild_shifts", guild_id=gid, saved="created"))

        if action == "set_warning_delay":
            panel_id = request.form.get("panel_id", "")
            panel = guild_data["panels"].get(panel_id)
            if not panel:
                abort(404, "Schicht-Panel nicht gefunden.")
            try:
                warning_delay_minutes = int(request.form.get("warning_delay_minutes", "5"))
            except ValueError:
                abort(400, "Ungültige Verwarnungsfrist.")
            if not 1 <= warning_delay_minutes <= 60:
                abort(400, "Die Verwarnungsfrist muss zwischen 1 und 60 Minuten liegen.")
            panel["warning_delay_minutes"] = warning_delay_minutes
            save_shift_state()
            _audit_dashboard_change(guild.id, "Schichtverwaltung", session.get("user_id"), f"Verwarnungsfrist für {panel.get('name', panel_id)} auf {warning_delay_minutes} Minuten gesetzt")
            return redirect(url_for("guild_shifts", guild_id=gid, saved="warning_delay"))
        if action == "set_reminder_message":
            panel_id = request.form.get("panel_id", "")
            panel = guild_data["panels"].get(panel_id)
            if not panel:
                abort(404, "Schicht-Panel nicht gefunden.")
            reminder_message = request.form.get("pause_reminder_message", "").strip()
            if not reminder_message or len(reminder_message) > 1500:
                abort(400, "Die Nachricht darf nicht leer sein und maximal 1500 Zeichen enthalten.")
            panel["pause_reminder_message"] = reminder_message
            save_shift_state()
            _audit_dashboard_change(guild.id, "Schichtverwaltung", session.get("user_id"), f"Pausen-Erinnerung für {panel.get('name', panel_id)} angepasst")
            return redirect(url_for("guild_shifts", guild_id=gid, saved="reminder_message"))
        if action == "delete_all":
            panel_items = list(guild_data["panels"].items())
            async def remove_all_panel_messages():
                for old_id, old_panel in panel_items:
                    old_channel = guild.get_channel(int(old_panel.get("panel_channel_id", 0)))
                    if isinstance(old_channel, discord.TextChannel) and old_panel.get("panel_message_id"):
                        try:
                            old_message = await old_channel.fetch_message(int(old_panel["panel_message_id"]))
                            await old_message.edit(content="This shift panel has been removed by a server administrator.", embed=None, view=None)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            pass
            if _bot and panel_items:
                try:
                    asyncio.run_coroutine_threadsafe(remove_all_panel_messages(), _bot.loop).result(timeout=30)
                except Exception as exc:
                    abort(502, "Could not deactivate all Discord shift panels: " + str(exc)[:200])
            removed_ids = set(guild_data["panels"])
            for item in guild_data["shifts"].values():
                if item.get("panel_id") in removed_ids and item.get("status") != "ended":
                    item["status"] = "ended"
                    item["ended_at"] = datetime.now(timezone.utc).isoformat()
                    item["pause_started_at"] = None
                    item["pause_until"] = None
                    item["warning_due_at"] = None
                    item["prompt_message_id"] = None
            guild_data["panels"] = {}
            save_shift_state()
            _audit_dashboard_change(guild.id, "Shift management", session.get("user_id"), f"Removed all {len(panel_items)} shift panels")
            return redirect(url_for("guild_shifts", guild_id=gid, saved="deleted_all"))
        if action == "delete":
            panel_id = request.form.get("panel_id", "")
            panel = guild_data["panels"].get(panel_id)
            if not panel:
                abort(404, "Schicht-Panel nicht gefunden.")
            active = [item for item in guild_data["shifts"].values()
                      if item.get("panel_id") == panel_id and item.get("status") != "ended"]
            if active:
                abort(409, "Das Panel hat noch aktive Schichten. Beende diese zuerst.")
            channel = guild.get_channel(int(panel.get("panel_channel_id", 0)))
            async def remove_panel_message():
                if isinstance(channel, discord.TextChannel) and panel.get("panel_message_id"):
                    try:
                        message = await channel.fetch_message(int(panel["panel_message_id"]))
                        await message.edit(content="Dieses Schicht-Panel wurde deaktiviert.", embed=None, view=None)
                    except (discord.NotFound, discord.Forbidden):
                        pass
            if _bot:
                asyncio.run_coroutine_threadsafe(remove_panel_message(), _bot.loop).result(timeout=20)
            guild_data["panels"].pop(panel_id, None)
            save_shift_state()
            _audit_dashboard_change(guild.id, "Schichtverwaltung", session.get("user_id"), f"Schicht-Panel {panel.get('name', panel_id)} gelöscht")
            return redirect(url_for("guild_shifts", guild_id=gid, saved="deleted"))
        abort(400, "Unbekannte Aktion.")

    from datetime import datetime as _dt
    panels = guild_data["panels"]
    shifts = guild_data["shifts"]
    limit = 5
    channels = [item for item in guild.text_channels]
    channel_options = '<option value="">Kanal auswählen …</option>' + ''.join(
        '<option value="' + str(item.id) + '">' + html.escape(item.name) + '</option>' for item in channels
    )
    panel_cards = []
    for panel_id, panel in panels.items():
        panel_shifts = [item for item in shifts.values() if item.get("panel_id") == panel_id]
        active_shifts = [item for item in panel_shifts if item.get("status") != "ended"]
        shift_rows = []
        for item in sorted(panel_shifts, key=lambda row: row.get("started_at", ""), reverse=True)[:30]:
            member = guild.get_member(int(item.get("user_id", 0)))
            member_name = member.display_name if member else ("User " + str(item.get("user_id", "unbekannt")))
            started = html.escape(str(item.get("started_at", "—"))[:19].replace("T", " "))
            status = "🟢 Im Dienst" if item.get("status") == "working" else ("☕ Pause" if item.get("status") == "paused" else "🔴 Beendet")
            shift_rows.append('<tr><td>' + html.escape(member_name) + '</td><td>' + status + '</td><td>' + started + '</td><td>' + str(int(item.get("warnings", 0))) + '/3</td></tr>')
        table = ('<div style="overflow-x:auto"><table><thead><tr><th>Mitglied</th><th>Status</th><th>Beginn (UTC)</th><th>Warnungen</th></tr></thead><tbody>' + ''.join(shift_rows) + '</tbody></table></div>') if shift_rows else '<p class="muted">Noch keine Schichten erfasst.</p>'
        warning_delay_form = '<form method="post" style="margin-top:12px">' + _csrf_field() + '<input type="hidden" name="action" value="set_warning_delay"><input type="hidden" name="panel_id" value="' + html.escape(panel_id, quote=True) + '"><label>Automatische Verwarnung nach (Minuten, 1–60)<input type="number" name="warning_delay_minutes" min="1" max="60" required value="' + str(int(panel.get("warning_delay_minutes", 5) or 5)) + '"></label><button type="submit">Verwarnungszeit speichern</button></form>'
        reminder_value = html.escape(str(panel.get("pause_reminder_message", "⏰ Deine Pause ist vorbei. Bist du wieder einsatzbereit? Bitte bestätige mit „Ja“. Wenn du nicht innerhalb von {warning_minutes} Minuten reagierst, erhältst du automatisch eine Verwarnung.")), quote=False)
        reminder_form = '<form method="post" style="margin-top:12px">' + _csrf_field() + '<input type="hidden" name="action" value="set_reminder_message"><input type="hidden" name="panel_id" value="' + html.escape(panel_id, quote=True) + '"><label>Nachricht bei Pausenende <small>Platzhalter: {mention}, {name}, {warning_minutes}</small><textarea name="pause_reminder_message" maxlength="1500" required rows="4">' + reminder_value + '</textarea></label><button type="submit">Pausen-Nachricht speichern</button></form>'
        delete_form = '<form method="post" style="margin-top:12px">' + _csrf_field() + '<input type="hidden" name="action" value="delete"><input type="hidden" name="panel_id" value="' + html.escape(panel_id, quote=True) + '"><button class="secondary" type="submit">Panel löschen</button></form>'
        panel_channel = guild.get_channel(int(panel.get("panel_channel_id", 0)))
        log_channel = guild.get_channel(int(panel.get("log_channel_id", 0)))
        panel_channel_name = "#" + panel_channel.name if panel_channel else "Kanal nicht verfügbar"
        log_channel_name = "#" + log_channel.name if log_channel else "Kanal nicht verfügbar"
        panel_cards.append(
            '<section class="card"><div class="pill">' + str(len(active_shifts)) + ' aktive Schichten</div><h2>' + html.escape(panel.get("name", "Schicht")) + '</h2>'
            '<p class="muted">Panel: ' + html.escape(panel_channel_name) + ' · Protokoll: ' + html.escape(log_channel_name) + ' · ID <code>' + html.escape(panel_id) + '</code></p>'
            + table + warning_delay_form + reminder_form + delete_form + '</section>'
        )
    saved_messages = {"created": "Shift panel created.", "deleted_all": "All shift panels were removed and active shifts were ended.", "deleted": "Shift panel deleted.", "warning_delay": "Verwarnungsfrist wurde gespeichert.", "reminder_message": "Pausen-Nachricht wurde gespeichert."}
    saved = '<div class="notice">✅ ' + saved_messages.get(request.args.get("saved", ""), "") + '</div>' if request.args.get("saved") in saved_messages else ""
    delete_all_form = '<form method="post" onsubmit="return confirm(&quot;Delete every shift panel and end active shifts?&quot;)">' + _csrf_field() + '<input type="hidden" name="action" value="delete_all"><button class="secondary" type="submit">Delete all shift panels</button></form>'
    body = (
        '<section class="card hero"><span class="pill">IRONWOLF · SHIFT TRACKER</span><h1>⏱️ Schichtverwaltung</h1>'
        '<p>Erstelle und verwalte Schicht-Panels direkt im Dashboard. Check-ins, Pausen, Rückmeldungen und Warnungen werden vom Discord-Bot erfasst und im gewählten Protokollkanal gespeichert.</p>'
        '<div class="grid"><div class="card"><div class="muted">Schicht-Panels</div><h2>' + str(len(panels)) + ' / ' + str(limit) + '</h2></div>'
        '<div class="card"><div class="muted">Aktive Schichten</div><h2>' + str(sum(1 for item in shifts.values() if item.get("status") != "ended")) + '</h2></div>'
        '<div class="card"><div class="muted">Plan</div><h2>' + ('Premium' if premium else 'Free') + '</h2></div></div>'
        + saved +
        '<h2>Neues Schicht-Panel</h2><form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="create">'
        '<label>Panel-Name (z. B. Polizei, EMS oder Feuerwehr)<input name="name" maxlength="50" minlength="2" required placeholder="Polizei"></label>'
        '<div class="grid"><label>Panel-Kanal<select name="channel_id" required>' + channel_options + '</select></label>'
        '<label>Protokoll-Kanal<select name="log_channel_id" required>' + channel_options + '</select></label>'
        '<label>Standard-Pausenlänge (Minuten)<input type="number" name="pause_minutes" min="1" max="480" value="15" required></label>'
        '<label>Automatische Verwarnung nach (Minuten, 1–60)<input type="number" name="warning_delay_minutes" min="1" max="60" value="5" required></label></div>'
        '<label>Nachricht bei Pausenende <small>Platzhalter: {mention}, {name}, {warning_minutes}</small><textarea name="pause_reminder_message" maxlength="1500" rows="4">' + "⏰ Deine Pause ist vorbei. Bist du wieder einsatzbereit? Bitte bestätige mit „Ja“. Wenn du nicht innerhalb von {warning_minutes} Minuten reagierst, erhältst du automatisch eine Verwarnung." + '</textarea></label>'
        '<label class="setting-row"><span><strong>Warnung bei „Nein“ aktivieren</strong><small>Nach drei Warnungen wird die Schicht automatisch beendet.</small></span><input type="checkbox" name="warnings_enabled" checked></label>'
        '<button type="submit">＋ Schicht-Panel erstellen und in Discord veröffentlichen</button></form></section>'
        '<section><h2>Existing shift panels</h2>' + delete_all_form + (''.join(panel_cards) if panel_cards else '<section class="card"><p>Noch keine Schicht-Panels erstellt.</p></section>') + '</section>'
        '<p><a href="/guild/' + gid + '">← Zur Serverübersicht</a></p>'
    )
    return _render(guild.name + " · Schichtverwaltung", body)



@app.route("/guild/<guild_id>/games", methods=["GET", "POST"])
def guild_games(guild_id):
    """Configure and launch all community games from the web dashboard."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    notice = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Please reload the page.")
        action = request.form.get("action", "") or ("post_game" if request.form.get("launch_game") else "")
        if action in {"save", "post_game"}:
            text_channels = {str(channel.id) for channel in guild.text_channels}
            counting_channel = request.form.get("counting_channel_id", "").strip()
            game_channels = {game: request.form.get("game_" + game + "_channel_id", "").strip() for game in ("flag", "math", "trivia")}
            for label, value in [("Counting channel", counting_channel)] + [(game.title() + " channel", value) for game, value in game_channels.items()]:
                if value and value not in text_channels:
                    abort(400, label + ": select a valid text channel.")
            selected_channels = [value for value in [counting_channel, *game_channels.values()] if value]
            if len(selected_channels) != len(set(selected_channels)):
                abort(400, "Bitte wähle für Counting und jedes Spiel einen eigenen Kanal.")
            cfg["ironwolf_games_enabled"] = request.form.get("ironwolf_games_enabled") == "on"
            cfg["counting_enabled"] = request.form.get("counting_enabled") == "on"
            cfg["counting_channel_id"] = int(counting_channel) if counting_channel else None
            for game, channel_id in game_channels.items():
                cfg["game_" + game + "_channel_id"] = int(channel_id) if channel_id else None
                cfg["game_" + game + "_enabled"] = request.form.get("game_" + game + "_enabled") == "on"
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "IronWolf Games", session.get("user_id"), "Game settings saved from the dashboard.")
            if action == "save":
                notice = '<div class="alert success">Game settings saved successfully.</div>'
        if action == "post_game":
            game_name = request.form.get("launch_game", "").strip().lower()
            if game_name not in {"flag", "math", "trivia"}:
                abort(400, "Unknown game.")
            if not cfg.get("ironwolf_games_enabled", False) or not cfg.get("game_" + game_name + "_enabled", False):
                abort(400, "Enable IronWolf Games and this game before posting a round.")
            if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
                abort(503, "The IronWolf bot is not connected right now.")
            try:
                future = asyncio.run_coroutine_threadsafe(_bot.send_ironwolf_game(guild.id, game_name), _bot.loop)
                channel = future.result(timeout=20)
                notice = '<div class="alert success">Game posted successfully in #' + html.escape(channel.name) + '.</div>'
                _audit_dashboard_change(guild.id, "IronWolf Games", session.get("user_id"), "Posted " + game_name + " game to #" + channel.name + ".")
            except Exception as exc:
                notice = '<div class="alert error">' + html.escape(str(exc)[:300]) + '</div>'
        elif action == "reset_counting":
            state = getattr(_bot, "game_data", {}).setdefault("counting_state", {}).setdefault(
                gid, {"count": 0, "last_user_id": None, "best": 0}
            )
            state["count"] = 0
            state["last_user_id"] = None
            _save_json(data_path("data.json"), _bot.game_data)
            notice = '<div class="alert success">Counting round reset. The best score was kept.</div>'
    cfg = _guild_config(guild.id)
    data_store = getattr(_bot, "game_data", {}) if _bot else {}
    counting = data_store.get("counting_state", {}).get(gid, {})
    stats = data_store.get("game_stats", {}).get(gid, {})
    ranking = sorted(
        ((int(points), str(user_id)) for user_id, points in stats.items()),
        reverse=True,
    )[:10]
    ranking_html = "".join(
        '<tr><td>' + str(index + 1) + '</td><td><code>' + html.escape(user_id) + '</code></td><td><strong>' + str(points) + '</strong></td></tr>'
        for index, (points, user_id) in enumerate(ranking)
    ) or '<tr><td colspan="3">No scores yet. Start a game to create the leaderboard.</td></tr>'
    channel_options = '<option value="">Select a channel</option>' + "".join(
        '<option value="' + str(channel.id) + '"' +
        (' selected' if str(cfg.get("counting_channel_id") or "") == str(channel.id) else '') +
        '>#' + html.escape(channel.name) + '</option>'
        for channel in guild.text_channels
    )
    def channel_options_for(current):
        return '<option value="">Select a channel</option>' + "".join(
            '<option value="' + str(channel.id) + '"' +
            (' selected' if str(current or "") == str(channel.id) else '') +
            '>#' + html.escape(channel.name) + '</option>'
            for channel in guild.text_channels
        )
    channel_options = channel_options_for(cfg.get("counting_channel_id"))
    def checked(key):
        return " checked" if cfg.get(key, False) else ""
    def game_card(key, title, description, emoji):
        enabled = cfg.get("game_" + key + "_enabled", False)
        selected_channel = cfg.get("game_" + key + "_channel_id") or cfg.get("game_channel_id")
        button = (
            '<button class="secondary" type="submit" name="launch_game" value="' + key + '"' + ('' if cfg.get("ironwolf_games_enabled") and enabled and selected_channel else ' disabled') + '>▶ Post a round</button>'
        )
        return (
            '<article class="card"><div class="pill">' + ('ENABLED' if enabled else 'DISABLED') + '</div>' +
            '<h2>' + emoji + ' ' + title + '</h2><p>' + description + '</p>' +
            '<label class="setting-toggle"><input type="checkbox" name="game_' + key + '_enabled"' + checked("game_" + key + "_enabled") + '> Spiel aktivieren</label>' +
            '<label>Eigener Kanal für ' + title + '<select name="game_' + key + '_channel_id">' + channel_options_for(selected_channel) + '</select></label>' + button + '</article>'
        )
    body = (
        '<section class="card"><span class="pill">GAMING CONTROL CENTER</span><h1>🎮 IronWolf Games</h1>'
        '<p>Configure your community games here. No Discord slash commands are needed. Choose the channels, enable the games and publish rounds directly from this dashboard.</p>'
        + notice +
        '<form method="post">' + _csrf_field() +
        '<label class="setting-toggle"><input type="checkbox" name="ironwolf_games_enabled"' + checked("ironwolf_games_enabled") + '> Enable IronWolf Games</label>' +
        '<h2>🔢 Counting</h2><label class="setting-toggle"><input type="checkbox" name="counting_enabled"' + checked("counting_enabled") + '> Enable Counting</label>' +
        '<label for="counting_channel_id">Counting channel (separate channel)</label><select id="counting_channel_id" name="counting_channel_id">' + channel_options + '</select>' +
        '<p class="muted">Members count in order from 1. The same member cannot post two numbers in a row. A wrong number resets the current round.</p>' +
        '<h2>🕹️ Spiele einzeln konfigurieren</h2><p class="muted">Jedes Spiel hat einen eigenen Bereich mit Aktivierung und eigenem Discord-Kanal.</p>' +
        '<section class="grid">' +
        game_card("flag", "Flag Guess", "Guess the country from its flag. Three possible answers.", "🚩") +
        game_card("math", "Math Game", "Solve a random calculation with three possible answers.", "➗") +
        game_card("trivia", "Trivia & Quiz", "Answer general knowledge questions with three possible answers.", "🧠") +
        '</section><button type="submit" name="action" value="save">Save game settings</button></form></section>' +
        '<section class="grid">' +
        '</section>' +
        '<section class="card"><h2>🔢 Counting status</h2><p>Current count: <strong>' + str(int(counting.get('count') or 0)) + '</strong> · Best: <strong>' + str(int(counting.get('best') or 0)) + '</strong></p>' +
        '<form method="post" class="inline-form">' + _csrf_field() + '<input type="hidden" name="action" value="reset_counting"><button class="secondary" type="submit">Reset current round</button></form></section>' +
        '<section class="card"><h2>🏆 Games leaderboard</h2><table><thead><tr><th>#</th><th>Discord User ID</th><th>Points</th></tr></thead><tbody>' + ranking_html + '</tbody></table></section>'
    )
    return _render(guild.name + " · IronWolf Games", body)



@app.route("/guild/<guild_id>/mini-games", methods=["GET", "POST"])
def guild_community_minigames(guild_id):
    """Launch the Evrima community mini-games directly from the dashboard."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    games = {
        "count": ("🔢", "Counting"),
        "flag": ("🚩", "Flag Guessing"),
        "dinoquiz": ("🦖", "Dino Quiz"),
        "quiz": ("🧠", "Quiz"),
        "hangman": ("🔤", "Hangman"),
        "scramble": ("🔀", "Word Scramble"),
    }
    notice = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Please reload the page.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "You need Administrator or Manage Server permissions.")
        if not _bot or not getattr(_bot, "loop", None) or not _bot.loop.is_running():
            abort(503, "The bot is not connected right now.")
        action = request.form.get("action", "").strip()
        game = request.form.get("game", "").strip().lower()
        channel_raw = request.form.get("channel_id", "").strip()
        if game not in games:
            abort(400, "Please select a valid mini-game.")
        if not channel_raw.isdigit():
            abort(400, "Please select a valid text channel.")
        channel = guild.get_channel(int(channel_raw))
        if not isinstance(channel, discord.TextChannel):
            abort(400, "Please select a valid text channel.")
        bot_member = guild.me
        if bot_member is None or not channel.permissions_for(bot_member).send_messages:
            abort(403, "The bot needs permission to send messages in the selected channel.")
        try:
            future = asyncio.run_coroutine_threadsafe(
                _bot.start_dashboard_minigame(guild, channel, game), _bot.loop
            )
            result = future.result(timeout=25)
            notice = '<div class="alert success">✅ ' + html.escape(str(result)) + '</div>'
            _audit_dashboard_change(guild.id, "Community Mini-Games", session.get("user_id"), str(result))
        except Exception as exc:
            notice = '<div class="alert error">⚠️ ' + html.escape(str(exc) or type(exc).__name__)[:500] + '</div>'
    channel_options = '<option value="">Select a text channel</option>' + "".join(
        '<option value="' + str(ch.id) + '">#' + html.escape(ch.name) + '</option>'
        for ch in guild.text_channels
    )
    game_options = "".join(
        '<option value="' + key + '">' + icon + ' ' + title + '</option>'
        for key, (icon, title) in games.items()
    )
    active_rounds = getattr(_bot, "_minigame_active_rounds", {}) if _bot else {}
    active_rows = []
    for (active_guild_id, channel_id), state in active_rounds.items():
        if active_guild_id != guild.id:
            continue
        channel = guild.get_channel(channel_id)
        active_rows.append(
            '<tr><td>' + html.escape(games.get(state.get("game"), ("🎮", state.get("game", "Game")))[1]) +
            '</td><td>' + ('#' + html.escape(channel.name) if channel else 'Unknown channel') +
            '</td><td><span class="pill">RUNNING</span></td></tr>'
        )
    active_html = "".join(active_rows) or '<tr><td colspan="3">No mini-game is currently running on this server.</td></tr>'
    body = (
        '<section class="card"><span class="pill">COMMUNITY GAMING</span><h1>🎮 Mini-Games Control Center</h1>'
        '<p>Start and stop all six community mini-games directly from this dashboard. No slash commands are used.</p>'
        + notice +
        '<form method="post">' + _csrf_field() +
        '<label>Mini-game</label><select name="game" required>' + game_options + '</select>'
        '<label>Discord text channel</label><select name="channel_id" required>' + channel_options + '</select>'
        '<button type="submit" name="action" value="launch">▶ Start game</button>'
        '<p class="muted">Select the same game and channel again to stop its active round. Only one game can run in a channel at a time.</p>'
        '</form></section>'
        '<section class="card"><h2>🟢 Active games</h2><table><thead><tr><th>Game</th><th>Channel</th><th>Status</th></tr></thead><tbody>' + active_html + '</tbody></table></section>'
        '<section class="card"><h2>Included games</h2><div class="grid">'
        + "".join('<article><h3>' + icon + ' ' + title + '</h3></article>' for icon, title in games.values()) +
        '</div><p>Points, individual leaderboards, the combined leaderboard, automatic next rounds and language menus are handled by the game engine.</p></section>'
        '<p><a href="/guild/' + gid + '">← Back to server dashboard</a></p>'
    )
    return _render(guild.name + " · Mini-Games", body)


@app.route("/guild/<guild_id>/economy", methods=["GET", "POST"])
def guild_economy(guild_id):
    """Configure the same SQLite settings consumed by the economy commands."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    db_path = data_path("ironwolf_economy.sqlite3")
    defaults = {
        "currency_name": "Hamburg-Dollar", "currency_emoji": "💶",
        "starting_balance": "500", "work_min": "100", "work_max": "300",
        "work_cooldown": "3600", "crime_min": "150", "crime_max": "600",
        "crime_cooldown": "1800", "crime_success_percent": "55",
        "police_catch_percent": "35", "crime_fine_percent": "20",
    }
    def load_economy_settings():
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db_path), timeout=15) as con:
            con.execute("""CREATE TABLE IF NOT EXISTS settings (
                guild_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY (guild_id, key))""")
            rows = con.execute("SELECT key, value FROM settings WHERE guild_id=?", (guild.id,)).fetchall()
        values = dict(defaults)
        values.update({str(key): str(value) for key, value in rows if key in defaults})
        return values
    values = load_economy_settings()
    result_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        if request.form.get("action") == "toggle_economy_module":
            disabled_modules = set(cfg.get("disabled_modules", []))
            if request.form.get("economy_enabled") == "on":
                disabled_modules.discard("Economy")
                state_label = "aktiviert"
            else:
                disabled_modules.add("Economy")
                state_label = "deaktiviert"
            cfg["disabled_modules"] = sorted(disabled_modules)
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Economy-Modul", session.get("user_id"), "Economy-Modul " + state_label + ".")
            return redirect(url_for("guild_economy", guild_id=gid))
        currency_name = request.form.get("currency_name", "").strip()
        currency_emoji = request.form.get("currency_emoji", "").strip()
        if not currency_name or len(currency_name) > 32 or not currency_emoji or len(currency_emoji) > 12:
            abort(400, "Währungsname (1–32 Zeichen) und Emoji (1–12 Zeichen) sind erforderlich.")
        numeric_rules = {
            "starting_balance": (0, 1_000_000_000),
            "work_min": (1, 1_000_000), "work_max": (1, 1_000_000),
            "crime_min": (1, 1_000_000), "crime_max": (1, 1_000_000),
            "work_cooldown": (60, 604800), "crime_cooldown": (60, 604800),
            "crime_success_percent": (0, 100), "police_catch_percent": (0, 100),
            "crime_fine_percent": (0, 100),
        }
        new_values = {"currency_name": currency_name, "currency_emoji": currency_emoji}
        for key, (minimum, maximum) in numeric_rules.items():
            raw = request.form.get(key, "").strip()
            try:
                number = int(raw)
            except (TypeError, ValueError):
                abort(400, "Ungültiger Zahlenwert für " + key + ".")
            if not minimum <= number <= maximum:
                abort(400, "Wert außerhalb des erlaubten Bereichs für " + key + ".")
            new_values[key] = str(number)
        if int(new_values["work_min"]) > int(new_values["work_max"]) or int(new_values["crime_min"]) > int(new_values["crime_max"]):
            abort(400, "Ein Mindestwert darf nicht größer als der zugehörige Höchstwert sein.")
        with sqlite3.connect(str(db_path), timeout=15) as con:
            con.execute("""CREATE TABLE IF NOT EXISTS settings (
                guild_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY (guild_id, key))""")
            con.executemany("""INSERT INTO settings(guild_id,key,value) VALUES(?,?,?)
                ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value""",
                [(guild.id, key, value) for key, value in new_values.items()])
            con.commit()
        _audit_dashboard_change(guild.id, "Wirtschaftssystem", session.get("user_id"), "Economy-Einstellungen über das Dashboard gespeichert.")
        return redirect(url_for("guild_economy", guild_id=gid))
    values = load_economy_settings()
    fields = [
        ("currency_name", "Währungsname", "text", 32),
        ("currency_emoji", "Währungs-Emoji", "text", 12),
        ("starting_balance", "Startguthaben", "number", None),
        ("work_min", "Arbeit: Mindestverdienst", "number", None),
        ("work_max", "Arbeit: Höchstverdienst", "number", None),
        ("work_cooldown", "Arbeit: Cooldown in Sekunden", "number", None),
        ("crime_min", "Crime: Mindestbeute", "number", None),
        ("crime_max", "Crime: Höchstbeute", "number", None),
        ("crime_cooldown", "Crime: Cooldown in Sekunden", "number", None),
        ("crime_success_percent", "Crime: Erfolgswahrscheinlichkeit (%)", "number", None),
        ("police_catch_percent", "Crime: Polizei-Erwischungswahrscheinlichkeit (%)", "number", None),
        ("crime_fine_percent", "Crime: Geldstrafe (%)", "number", None),
    ]
    form_fields = ''.join(
        '<label for="' + key + '">' + html.escape(label) + '</label>'
        '<input id="' + key + '" name="' + key + '" type="' + kind + '"'
        + (' maxlength="' + str(limit) + '"' if limit else ' min="0"')
        + ' value="' + html.escape(str(values[key]), quote=True) + '" required>'
        for key, label, kind, limit in fields
    )
    economy_enabled = "Economy" not in set(_guild_config(guild.id).get("disabled_modules", []))
    module_toggle = (
        '<section class="card"><h2>⚙️ Economy-Modul</h2>'
        '<p>Schaltet alle Economy-Befehle dieses Servers gemeinsam an oder aus: Prefix-Befehle wie <code>!work</code>, <code>!crime</code> und <code>!pay</code> sowie die Economy-Slash-Befehle.</p>'
        '<form method="post">' + _csrf_field() +
        '<input type="hidden" name="action" value="toggle_economy_module">'
        '<label style="display:flex;align-items:center;gap:10px"><input type="checkbox" name="economy_enabled"'
        + (' checked' if economy_enabled else '') +
        '> Economy aktiviert</label>'
        '<button type="submit">Economy-Status speichern</button></form>'
        '<p class="muted">Wenn ausgeschaltet, werden die Economy-Befehle in diesem Server blockiert. Andere Server bleiben unverändert.</p></section>'
    )
    body = (
        module_toggle +
        '<section class="card"><span class="pill">ECONOMY CONTROL</span><h1>💰 Wirtschaftssystem</h1>'
        '<p>Diese Werte werden in derselben SQLite-Tabelle gespeichert, die die Economy-Befehle lesen. Änderungen wirken auf die Economy-Funktionen, sobald das Economy-Modul geladen ist.</p>'
        '<form method="post">' + _csrf_field() + form_fields
        + '<button type="submit">Wirtschaftseinstellungen speichern</button></form>'
        '<p class="muted">Cooldowns werden in Sekunden angegeben. Bereits vorhandene Kontostände werden nicht zurückgesetzt; das Startguthaben gilt für neu angelegte Konten.</p>'
        '</section><p><a class="button secondary" href="/guild/' + gid + '">← Zur Serververwaltung</a></p>'
    )
    return _render(guild.name + " · Wirtschaftssystem", body)


@app.route("/guild/<guild_id>/verification", methods=["GET", "POST"])
def guild_verification(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    result_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        if request.form.get("action") == "delete_verification":
            old_channel = guild.get_channel(int(cfg.get("verify_channel") or 0))
            old_message_id = cfg.get("verify_message_id")
            async def delete_verification_message():
                if not old_message_id or not isinstance(old_channel, discord.TextChannel):
                    return
                try:
                    message = await old_channel.fetch_message(int(old_message_id))
                    await message.delete()
                except discord.NotFound:
                    pass
            try:
                asyncio.run_coroutine_threadsafe(delete_verification_message(), _bot.loop).result(timeout=20)
                cfg.pop("verify_message_id", None)
                _save_json(data_path("config.json"), _config)
                _audit_dashboard_change(guild.id, "Verifizierung", session.get("user_id"), "Änderung gespeichert")
                return redirect(url_for("guild_verification", guild_id=gid))
            except Exception as exc:
                result_html = '<div class="notice">⚠️ Löschen fehlgeschlagen: ' + html.escape(str(exc)[:300]) + '</div>'
        try:
            channel_id = int(request.form.get("channel_id", ""))
            verified_role_id = int(request.form.get("verified_role_id", ""))
            unverified_raw = request.form.get("unverified_role_id", "").strip()
            unverified_role_id = int(unverified_raw) if unverified_raw else None
        except ValueError:
            abort(400, "Bitte einen gültigen Kanal und eine Verifizierungsrolle auswählen.")
        channel = guild.get_channel(channel_id)
        verified_role = guild.get_role(verified_role_id)
        unverified_role = guild.get_role(unverified_role_id) if unverified_role_id else None
        bot_member = guild.me
        if not isinstance(channel, discord.TextChannel) or verified_role is None:
            abort(400, "Ungültiger Verifizierungskanal oder ungültige Rolle.")
        if bot_member is None or verified_role.is_default() or verified_role >= bot_member.top_role:
            abort(400, "Die Bot-Rolle muss über der Verifizierungsrolle stehen.")
        if unverified_role and (unverified_role.is_default() or unverified_role >= bot_member.top_role):
            abort(400, "Die Bot-Rolle muss über der zu entfernenden Rolle stehen.")
        if unverified_role and unverified_role.id == verified_role.id:
            abort(400, "Die zu vergebende und die zu entfernende Rolle müssen unterschiedlich sein.")
        mode = request.form.get("mode", "click")
        if mode not in ("click", "code", "website"):
            abort(400, "Ungültiger Verifizierungsmodus.")
        if mode == "website" and not _website_verify_oauth_ready():
            abort(503, "Website Verify benötigt WEBSITE_VERIFY_REDIRECT_URI mit dem HTTPS-Pfad /verify/website/callback.")
        title = request.form.get("title", "").strip()[:256] or "🔐 Server-Verifizierung"
        description = request.form.get("description", "").strip()[:4000] or "Lies die Serverregeln und klicke auf den Button, um dich zu verifizieren."
        button_label = request.form.get("button_label", "").strip()[:80] or "Verifizieren"
        emoji = request.form.get("emoji", "").strip()[:100] or "✅"
        old_verify_channel_id = cfg.get("verify_channel")
        old_verify_message_id = cfg.get("verify_message_id")
        cfg.update({
            "verify_channel": channel.id, "verified_role": verified_role.id,
            "unverified_role": unverified_role.id if unverified_role else None,
            "verify_mode": mode, "verify_button_label": button_label, "verify_button_emoji": emoji,
            "verify_embed_title": title, "verify_embed_description": description,
        })
        async def publish_verification():
            if bot_member is None or not channel.permissions_for(bot_member).send_messages or not channel.permissions_for(bot_member).embed_links:
                raise PermissionError("Der Bot benötigt in diesem Kanal die Rechte „Nachrichten senden“ und „Links einbetten“.")
            view_cls = getattr(sys.modules.get("__main__"), "VerifyView", None) or getattr(sys.modules.get("bot"), "VerifyView", None)
            if view_cls is None:
                raise RuntimeError("VerifyView wurde nicht gefunden.")
            raw_embed_color = str(cfg.get("default_embed_color", "5865F2")).strip().lstrip("#")
            if not re.fullmatch(r"[0-9a-fA-F]{6}", raw_embed_color):
                raw_embed_color = "5865F2"
            embed = discord.Embed(title=title, description=description, color=discord.Color(int(raw_embed_color, 16)))
            embed.set_footer(text=f"IronWolf · Verify User: {len(verified_role.members)}")
            if old_verify_message_id and str(old_verify_channel_id) == str(channel.id):
                try:
                    old_message = await channel.fetch_message(int(old_verify_message_id))
                    await old_message.edit(embed=embed, view=view_cls(button_label, emoji, mode))
                    return old_message.id, "Verifizierungs-Panel wurde aktualisiert."
                except discord.NotFound:
                    pass
            message = await channel.send(embed=embed, view=view_cls(button_label, emoji, mode), allowed_mentions=discord.AllowedMentions.none())
            return message.id, "Verifizierungs-Panel wurde erstellt."
        try:
            message_id, message = asyncio.run_coroutine_threadsafe(publish_verification(), _bot.loop).result(timeout=25)
            cfg["verify_message_id"] = message_id
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Verifizierung", session.get("user_id"), "Änderung gespeichert")
            result_html = '<div class="notice">✅ ' + html.escape(message) + ' in #' + html.escape(channel.name) + '.</div>'
        except Exception as exc:
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Verifizierung", session.get("user_id"), "Änderung gespeichert")
            result_html = '<div class="notice">⚠️ ' + html.escape(str(exc)[:400] or type(exc).__name__) + '</div>'
    channels = _guild_channels(guild)
    roles = _guild_roles(guild)
    def options(items, current, empty_label="— Nicht festgelegt —"):
        out = [f'<option value="">{empty_label}</option>']
        for item_id, name in items:
            selected = " selected" if str(item_id) == str(current or "") else ""
            out.append(f'<option value="{item_id}"{selected}>{html.escape(name)}</option>')
        return "".join(out)
    mode = cfg.get("verify_mode", "click")
    body = (
        f'<span class="pill">IRONWOLF · VERIFICATION CENTER</span><h1 style="margin-top:12px">🔐 Verifizierung · {html.escape(guild.name)}</h1>'
        '<p class="muted">Erstelle ein neues Verifizierungs-Panel oder bearbeite das gespeicherte Panel. Beim Speichern wird die vorhandene Nachricht nach Möglichkeit aktualisiert.</p>'
        + result_html +
        '<section class="card"><form method="post">' + _csrf_field() +
        '<label>Verifizierungskanal</label><select name="channel_id" required>' + options(channels, cfg.get("verify_channel"), "— Textkanal auswählen —") + '</select>'
        + '<label>Rolle nach Verifizierung vergeben</label><select name="verified_role_id" required>' + options(roles, cfg.get("verified_role"), "— Rolle auswählen —") + '</select>'
        + '<label>Rolle nach Verifizierung entfernen (optional)</label><select name="unverified_role_id">' + options(roles, cfg.get("unverified_role")) + '</select>'
        + '<label>Verifizierungsmethode</label><select name="mode"><option value="click"' + (' selected' if mode == "click" else '') + '>Button klicken</option><option value="code"' + (' selected' if mode == "code" else '') + '>Bild-Captcha</option><option value="website"' + (' selected' if mode == "website" else '') + '>Website Verify (Discord OAuth2)</option></select>'
        + '<label>Embed-Titel</label><input name="title" maxlength="256" value="' + html.escape(str(cfg.get("verify_embed_title", "🔐 Server-Verifizierung")), quote=True) + '">'
        + '<label>Description</label><textarea name="description" maxlength="4000">' + html.escape(str(cfg.get("verify_embed_description", "Lies die Serverregeln und klicke auf den Button, um dich zu verifizieren."))) + '</textarea>'
        + '<label>Button-Text</label><input name="button_label" maxlength="80" value="' + html.escape(str(cfg.get("verify_button_label", "Verifizieren")), quote=True) + '">'
        + '<label>Button-Emoji</label><input name="emoji" maxlength="100" value="' + html.escape(str(cfg.get("verify_button_emoji", "✅")), quote=True) + '">'
        + '<button type="submit">Verifizierung speichern und veröffentlichen</button></form><form method="post" onsubmit="return confirm(\'Verifizierungsnachricht wirklich löschen?\')">' + _csrf_field() + '<input type="hidden" name="action" value="delete_verification"><button type="submit" class="secondary">🗑️ Verifizierungsnachricht löschen</button></form></section>'
        + f'<p><a class="button secondary" href="/guild/{gid}">← Zur Serververwaltung</a></p>'
    )
    return _render(guild.name + " · Verifizierung", body)


@app.route("/guild/<guild_id>/server-booster", methods=["GET", "POST"])
@app.route("/guild/<guild_id>/serverboost", methods=["GET", "POST"])
@app.route("/guild/<guild_id>/server-boost", methods=["GET", "POST"])
def guild_server_boost(guild_id):
    """Configure boost announcements and the optional booster role."""
    print(f"[DASHBOARD] Server-Booster route opened for guild {guild_id}.", flush=True)
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        channel_id = request.form.get("channel_id", "").strip()
        role_id = request.form.get("role_id", "").strip()
        message = request.form.get("message", "").strip()[:1800]
        if channel_id and not any(str(cid) == channel_id for cid, _ in _guild_channels(guild)):
            abort(400, "Bitte wähle einen gültigen Textkanal.")
        if role_id and not any(str(rid) == role_id for rid, _ in _guild_roles(guild)):
            abort(400, "Bitte wähle eine gültige Rolle.")
        cfg["server_boost_enabled"] = request.form.get("enabled") == "on"
        cfg["server_boost_channel_id"] = int(channel_id) if channel_id.isdigit() else None
        cfg["server_boost_role_id"] = int(role_id) if role_id.isdigit() else None
        cfg["server_boost_message"] = message or "🚀 Danke {mention} für den Server-Boost von **{server}**!"
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Server-Boost", session.get("user_id"), "Boost-Einstellungen gespeichert")
        return redirect(url_for("guild_server_boost", guild_id=gid, saved="1"))
    channels = _guild_channels(guild)
    roles = _guild_roles(guild)
    selected_channel = str(cfg.get("server_boost_channel_id") or "")
    selected_role = str(cfg.get("server_boost_role_id") or "")
    channel_options = '<option value="">— Kanal auswählen —</option>' + "".join(
        '<option value="' + str(cid) + '"' + (' selected' if str(cid) == selected_channel else '') + '>' + html.escape(name) + '</option>'
        for cid, name in channels
    )
    role_options = '<option value="">— Keine Booster-Rolle —</option>' + "".join(
        '<option value="' + str(rid) + '"' + (' selected' if str(rid) == selected_role else '') + '>' + html.escape(name) + '</option>'
        for rid, name in roles
    )
    saved = '<div class="notice">Einstellungen gespeichert.</div>' if request.args.get("saved") else ""
    enabled = " checked" if cfg.get("server_boost_enabled", False) else ""
    message = html.escape(str(cfg.get("server_boost_message") or "🚀 Danke {mention} für den Server-Boost von **{server}**!"), quote=True)
    body = (
        '<span class="pill">SERVER-BOOST</span><h1 style="margin-top:12px">Server-Booster</h1>'
        '<p class="muted">Konfiguriere die Nachricht bei einem neuen Boost und optional eine Booster-Rolle.</p>'
        + saved + '<section class="card"><form method="post">' + _csrf_field()
        + '<div class="row"><strong>Boost-System aktivieren</strong><label class="check"><input type="checkbox" name="enabled"' + enabled + '> Enabled</label></div>'
        + '<label for="channel_id">Ankündigungskanal</label><select id="channel_id" name="channel_id">' + channel_options + '</select>'
        + '<label for="role_id">Booster-Rolle (optional)</label><select id="role_id" name="role_id">' + role_options + '</select>'
        + '<label for="message">Boost-Nachricht</label><textarea id="message" name="message" maxlength="1800" required>' + message + '</textarea>'
        + '<p class="muted">Platzhalter: <code>{mention}</code> für das Mitglied und <code>{server}</code> für den Servernamen.</p>'
        + '<button type="submit">Einstellungen speichern</button></form></section>'
        + '<p><a class="button secondary" href="/guild/' + gid + '">Zur Serververwaltung</a></p>'
    )
    return _render(guild.name + " · Server-Booster", body)


@app.route("/guild/<guild_id>/quick-support", methods=["GET", "POST"])
def guild_quick_support(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        enabled = request.form.get("quick_support_enabled") == "on"
        channel_raw = request.form.get("quick_support_channel_id", "").strip()
        role_raw = request.form.get("quick_support_role_id", "").strip()
        try:
            channel_id = int(channel_raw) if channel_raw else None
            role_id = int(role_raw) if role_raw else None
        except ValueError:
            abort(400, "Ungültige Kanal- oder Rollen-ID.")
        channel = guild.get_channel(channel_id) if channel_id else None
        role = guild.get_role(role_id) if role_id else None
        if enabled and not isinstance(channel, discord.TextChannel):
            abort(400, "Bitte wähle einen gültigen Quick-Support-Textkanal.")
        if enabled and (role is None or role.is_default() or role.managed):
            abort(400, "Bitte wähle eine gültige Support-Rolle für Quick Support.")
        if channel_id and not isinstance(channel, discord.TextChannel):
            abort(400, "Bitte wähle einen gültigen Textkanal.")
        if role_id and (role is None or role.is_default() or role.managed):
            abort(400, "Bitte wähle eine gültige Support-Rolle.")
        cfg["quick_support_enabled_global"] = enabled
        cfg["quick_support_channel_id"] = channel.id if channel else None
        cfg["quick_support_role_id"] = role.id if role else None
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Quick Support", session.get("user_id"), "Eigenständiger Support-Kanal und Support-Rolle gespeichert")
        return redirect(url_for("guild_quick_support", guild_id=guild.id, saved="1"))
    enabled = cfg.get("quick_support_enabled_global", True)
    channel_id = cfg.get("quick_support_channel_id")
    role_id = cfg.get("quick_support_role_id")
    channels = sorted(
        [(channel.id, "#" + channel.name) for channel in guild.text_channels],
        key=lambda item: item[1].lower(),
    )
    roles = sorted(
        [(role.id, "@" + role.name) for role in guild.roles if not role.is_default() and not role.managed],
        key=lambda item: item[1].lower(),
    )
    def _quick_support_options(items, current, empty_label):
        out = [f'<option value="">{empty_label}</option>']
        for item_id, name in items:
            selected = " selected" if str(item_id) == str(current or "") else ""
            out.append(f'<option value="{item_id}"{selected}>{html.escape(name)}</option>')
        return "".join(out)
    channel_options = _quick_support_options(channels, channel_id, "— Quick-Support-Kanal auswählen —")
    role_options = _quick_support_options(roles, role_id, "— Support-Rolle auswählen —")
    selected_channel = guild.get_channel(int(channel_id)) if str(channel_id or "").isdigit() else None
    selected_role = guild.get_role(int(role_id)) if str(role_id or "").isdigit() else None
    body = (
        '<span class="pill">IRONWOLF · QUICK SUPPORT</span><h1 style="margin-top:12px">🆘 Quick Support</h1>'
        '<p class="muted">Quick Support ist ein eigenständiger Support-Kanal und unabhängig vom Ticket-Modul. Mitglieder schreiben direkt in den ausgewählten Kanal; die ausgewählte Support-Rolle wird benachrichtigt.</p>'
        + ('<div class="notice">Einstellungen gespeichert.</div>' if request.args.get("saved") else '')
        + '<section class="card"><h2>Eigenständigen Support-Kanal konfigurieren</h2><form method="post">' + _csrf_field()
        + '<label class="check"><input type="checkbox" name="quick_support_enabled" value="on"'
        + (' checked' if enabled else '') + '> Quick Support aktivieren</label>'
        + '<label>Quick-Support-Kanal</label><select name="quick_support_channel_id">' + channel_options + '</select>'
        + '<label>Support-Rolle</label><select name="quick_support_role_id">' + role_options + '</select>'
        + '<p class="muted">Wenn ein Mitglied im ausgewählten Kanal schreibt, wird die Support-Rolle höchstens einmal alle fünf Minuten pro Mitglied benachrichtigt. Ticket-Panels und Ticket-Einstellungen werden dafür nicht verwendet.</p>'
        + '<button type="submit">Einstellungen speichern</button></form></section>'
        + '<section class="card"><h2>Aktuelle Konfiguration</h2><p><strong>Kanal:</strong> '
        + (html.escape("#" + selected_channel.name) if isinstance(selected_channel, discord.TextChannel) else 'Nicht ausgewählt')
        + '<br><strong>Support-Rolle:</strong> '
        + (html.escape("@" + selected_role.name) if selected_role else 'Nicht ausgewählt')
        + '<br><strong>Status:</strong> ' + ('Aktiv' if enabled else 'Deaktiviert')
        + '</p></section>'
    )
    return _render(guild.name + " · Quick Support", body)


@app.route("/guild/<guild_id>/ai", methods=["GET", "POST"])
def guild_ai_knowledge(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    result_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        action = request.form.get("action", "save")
        if not guild_has_feature(cfg, "ticket"):
            abort(403, "KI-Assistent und KI-Wissen sind Premium-Funktionen. Verknüpfe Premium mit diesem Server.")
        if action == "save":
            ai_enabled = request.form.get("ai_enabled") == "on"
            ai_channel_raw = request.form.get("ai_channel_id", "").strip()
            valid_channel_ids = {str(channel.id) for channel in guild.text_channels}
            if ai_enabled and ai_channel_raw not in valid_channel_ids:
                abort(400, "Bitte wähle einen gültigen Textkanal für den KI-Assistenten.")
            if ai_channel_raw and ai_channel_raw not in valid_channel_ids:
                abort(400, "Bitte wähle einen gültigen Textkanal.")
            cfg["ai_enabled_global"] = ai_enabled
            cfg["ai_mode"] = "channel"
            cfg["ai_channel_id"] = int(ai_channel_raw) if ai_channel_raw else None
            cfg["ai_custom_instructions"] = request.form.get("custom_instructions", "").strip()[:2000]
        entries = cfg.setdefault("ai_knowledge", [])
        if not isinstance(entries, list):
            entries = cfg["ai_knowledge"] = []
        if action == "add":
            value = request.form.get("knowledge_text", "").strip()
            if not value:
                abort(400, "Der Wissenseintrag darf nicht leer sein.")
            entries.append({"text": value[:1000], "source": "Dashboard", "author_id": str(session.get("user_id", "")), "created_at": datetime.now(timezone.utc).isoformat()})
            del entries[:-80]
        elif action.startswith("delete:"):
            try:
                index = int(action.split(":", 1)[1])
                if 0 <= index < len(entries):
                    entries.pop(index)
            except ValueError:
                abort(400, "Ungültiger Wissenseintrag.")
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "KI-Wissen", session.get("user_id"), "KI-Einstellungen gespeichert")
        return redirect(url_for("guild_ai_knowledge", guild_id=guild.id, saved="1"))
    entries = cfg.get("ai_knowledge", [])
    if not isinstance(entries, list):
        entries = []
    # Only entries explicitly created in the dashboard are displayed here.
    entries = [item for item in entries if isinstance(item, dict) and item.get("source") == "Dashboard"]
    custom = html.escape(str(cfg.get("ai_custom_instructions", "")), quote=True)
    body = (
        '<span class="pill">IRONWOLF · AI CONTROL</span><h1 style="margin-top:12px">🤖 KI-Assistent & Serverwissen</h1>'
        '<p class="muted">Dieses Wissen gilt nur für diesen Discord-Server. Der KI-Assistent antwortet ausschließlich im ausgewählten öffentlichen Textkanal. Ticket-KI ist nicht verfügbar.</p>'
        + ('<p class="muted">AI provider: KI-Anbieter API key detected.</p>' if (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")) else '<div class="notice">AI replies are unavailable until GEMINI_API_KEY is added to the Railway service variables.</div>')
        + ('<div class="notice">Einstellungen gespeichert.</div>' if request.args.get("saved") else '')
        + '<section class="card"><h2>KI-Assistent</h2><form method="post">' + _csrf_field()
        + ('<label class="check"><input type="checkbox" name="ai_enabled" value="on"' + (' checked' if cfg.get("ai_enabled_global", guild_has_feature(cfg, "ticket")) else '') + '> KI-Assistent für diesen Server aktivieren</label>' if guild_has_feature(cfg, "ticket") else '<div style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong><label class="check"><input type="checkbox" disabled> KI-Assistent für diesen Server aktivieren</label></div>')
        + '<p class="muted">Der KI-Assistent antwortet ausschließlich im ausgewählten Textkanal. KI in Tickets ist deaktiviert; Bildgenerierung findest du als eigenes Modul unter „AI & Creation“.</p>'
        + '<input type="hidden" name="ai_mode" value="channel">'
        + (('<label for="ai_channel_id">KI-Kanal (für Kanal-Modus)</label><select id="ai_channel_id" name="ai_channel_id"><option value="">— Textkanal auswählen —</option>' + ''.join('<option value="' + str(channel.id) + '"' + (' selected' if str(cfg.get("ai_channel_id") or "") == str(channel.id) else '') + '>#' + html.escape(channel.name) + '</option>' for channel in guild.text_channels) + '</select>') if guild_has_feature(cfg, "ticket") else '<div style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong><select disabled><option>KI-Kanal</option></select></div>')
        + '<p class="muted">Wähle genau einen Textkanal. Außerhalb dieses Kanals antwortet der KI-Assistent nicht.</p>'
        + '<label>Zusätzliche KI-Anweisungen</label><textarea name="custom_instructions" maxlength="2000" rows="5">' + custom + '</textarea>'
        + '<button type="submit">KI-Einstellungen speichern</button></form></section>'
        + '<section class="card"><h2>Wissen manuell hinzufügen</h2><form method="post">' + _csrf_field()
        + '<input type="hidden" name="action" value="add"><label>Serverwissen / Regel / häufige Lösung</label><textarea name="knowledge_text" maxlength="1000" rows="4" required placeholder="Beispiel: Für die Whitelist muss zuerst ..."></textarea>'
        + '<button type="submit">Wissen speichern</button></form></section>'
        + '<section class="card"><h2>Gespeichertes Wissen (' + str(len(entries)) + '/80)</h2>'
    )
    if entries:
        for index, item in enumerate(entries):
            value = item.get("text", "") if isinstance(item, dict) else str(item)
            source = item.get("source", "Dashboard") if isinstance(item, dict) else "Dashboard"
            body += '<div class="notice"><strong>' + html.escape(str(source)) + '</strong><p>' + html.escape(str(value)) + '</p><form method="post">' + _csrf_field() + '<input type="hidden" name="action" value="delete:' + str(index) + '"><button class="secondary" type="submit">Eintrag löschen</button></form></div>'
    else:
        body += '<p class="muted">Noch keine Einträge vorhanden.</p>'
    body += '</section><p><a class="button secondary" href="/guild/' + str(guild.id) + '">Zur Serververwaltung</a></p>'
    return _render(guild.name + " · KI-Wissen", body)


def _ticket_emoji_select(name, current="", guild=None):
    """Render a collapsible five-column emoji picker with working favorites and selection preview."""
    unicode_emojis = """🎫 💬 ❓ 🛠️ 🚨 ⚖️ 💳 📝 🤝 🛡️ 😀 😂 😊 😍 😎 🤔 😢 😭 😡 🥳 ❤️ 🧡 💛 💚 💙 💜 🖤 🤍 💔 💯 👋 👍 👎 👏 🙌 🙏 💪 👀 👤 🧑‍💻 🐶 🐱 🦊 🐻 🐼 🦁 🐸 🐵 🐧 🦄 🌲 🌳 🌴 🌵 🌹 🌻 🌈 ☀️ 🌙 🔥 🎉 🎊 🎁 🏆 🥇 🎯 🎮 🎲 🎨 🎭 💻 📱 🖥️ ⚙️ 🔧 🔨 🧰 🔒 🔑 🔔 📁 📂 📋 📌 📎 📅 📊 📈 📉 📄 🚀 🚗 ✈️ 🚁 🚢 🚲 🏠 🏢 🏥 🏰 😃 😄 😁 😆 😅 🤣 🙂 🙃 😉 😇 🥰 🤩 🤓 🧐 🤗 🤫 😐 🙄 😏 😣 😥 😮 😴 😌 😛 😜 😝 🤑 😲 😞 😤 🤯 😱 🥶 😳 🤪 🤢 🤮 🤧 😷 🤒 🤕 😈 👿 💀 ☠️ 👻 👽 💩 🎃 🙈 🙉 🙊 💘 💝 💖 💗 💓 💞 💕 💟 ❣️ 💢 💫 💦 💨 🏳️‍🌈 👌 🤌 🤞 🤟 🤘 🤙 👈 👉 👆 👇 ☝️ ✊ 👊 🤛 🤜 🫶 👐 🤲 ✍️ 💅 🦾 🦿 🧠 🫀 🫁 🦷 👁️ 👅 👄 👶 👨 👩 👮 🕵️ 🥷 👷 🤴 👸 🧙 🧚 🧛 🧜 🦸 🦹 🧟 🐭 🐹 🐰 🐨 🐯 🐮 🐷 🐔 🐦 🦆 🦅 🦉 🦇 🐺 🐴 🐝 🦋 🐞 🐢 🐍 🦎 🦖 🐙 🦑 🦀 🐠 🐟 🐬 🐳 🦈 🐊 🐘 🦒 🦘 🦬 🐎 🐕 🐈 🦜 🦢 🐇 🦝 🦦 🐉 🐲 🌱 🌿 ☘️ 🍀 🍃 🍂 🍁 🍄 🌷 🥀 🪷 🌺 🌸 🌼 🌞 🌝 🌛 🌜 🌕 🌎 🪐 ✨ ⚡ ☄️ 🌪️ 🌊 ⛈️ 🌨️ ❄️ ☃️ 💧 🎆 🎇 🧨 🎈 🎟️ 🏅 🎖️ 🎳 🕹️ ♟️ 🧵 🧶 👓 🕶️ 👑 🎩 🧢 💍 💎 🔊 📢 📣 🎵 🎶 🎤 🎧 🎸 🥁 📞 🔋 🔌 🖨️ ⌨️ 🖱️ 💾 💿 🎥 🎬 📺 📷 🔍 💡 📚 📜 📰 💰 🪙 💵 💶 💸 🧾 ✉️ 📧 📦 ✏️ 🖊️ 🖌️ 💼 🗂️ 📆 🗓️ 📍 ✂️ 🗑️ 🔐 🗝️ 🪓 ⛏️ ⚔️ 🏹 🪚 🔩 🪛 🧲 🧪 🔬 🔭 💉 💊 🩹 🩺 🚪 🛋️ 🚽 🚿 🧼 🧯 🛒 🪪 🚮 ♿ ⬆️ ➡️ ⬇️ ⬅️ 🔄 ☮️ ☯️ ✝️ ☪️ ✡️ ♈ ♉ ♊ ♋ ♌ ♍ ♎ ♏ ♐ ♑ ♒ ♓"""
    choices = []
    seen = set()
    if guild is not None:
        for custom in sorted(getattr(guild, "emojis", []), key=lambda item: item.name.casefold()):
            value = f"<a:{custom.name}:{custom.id}>" if custom.animated else f"<:{custom.name}:{custom.id}>"
            if value not in seen:
                choices.append((value, f":{custom.name}:", str(custom.url)))
                seen.add(value)
    for emoji in unicode_emojis.split():
        if emoji not in seen:
            choices.append((emoji, emoji, ""))
            seen.add(emoji)
    selected = str(current or "")
    if selected and selected not in seen:
        choices.insert(0, (selected, selected, ""))
    field_name = html.escape(name, quote=True)
    items = []
    for value, label, image_url in choices:
        safe_value = html.escape(value, quote=True)
        safe_label = html.escape(label, quote=True)
        visual = ('<img src="' + html.escape(image_url, quote=True) + '" alt="' + safe_label + '">'
                  if image_url else (html.escape(value) if value else "—"))
        items.append(
            '<div class="ticket-emoji-tile" data-value="' + safe_value + '" data-label="' + safe_label + '">'
            '<button type="button" class="ticket-emoji-choice" title="' + safe_label + '" aria-label="' + safe_label + '">' + visual + '</button>'
            '<button type="button" class="ticket-emoji-fav" title="Zu Favoriten hinzufügen" aria-label="Favorit umschalten">☆</button></div>'
        )
    return (
        '<div class="ticket-emoji-picker" data-field="' + field_name + '">'
        '<input type="hidden" name="' + field_name + '" value="' + html.escape(selected, quote=True) + '">'
        '<div class="ticket-emoji-toolbar">'
        '<span class="ticket-emoji-preview" aria-live="polite">Ausgewählt: <strong class="ticket-emoji-preview-value">Kein Emoji</strong></span>'
        '<button type="button" class="ticket-emoji-toggle" aria-expanded="false">😀 Emoji-Auswahl öffnen</button>'
        '</div>'
        '<div class="ticket-emoji-panel" hidden>'
        '<div class="ticket-emoji-toolbar"><button type="button" class="ticket-emoji-favorites" aria-pressed="false">☆ Favoriten anzeigen</button>'
        '<span class="ticket-emoji-hint">Stern drücken, um ein Emoji zu favorisieren.</span></div>'
        '<div class="ticket-emoji-grid">' + ''.join(items) + '</div></div></div>'
        '<style>.ticket-emoji-toolbar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin:8px 0}.ticket-emoji-toggle,.ticket-emoji-favorites{border:1px solid var(--border,#475569);border-radius:8px;padding:8px 12px;background:var(--surface-2,#263244);color:inherit;cursor:pointer}.ticket-emoji-preview{display:inline-flex;align-items:center;gap:7px;font-size:13px}.ticket-emoji-preview-value{font-size:20px}.ticket-emoji-hint{font-size:12px;color:var(--muted,#94a3b8)}.ticket-emoji-panel{margin-top:8px}.ticket-emoji-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:7px;max-height:330px;overflow-y:auto;padding:8px;border:1px solid var(--border,#334155);border-radius:12px}.ticket-emoji-tile{position:relative;min-width:0;min-height:48px;display:flex;align-items:center;justify-content:center;border:1px solid var(--border,#334155);border-radius:9px;background:var(--surface-2,#263244)}.ticket-emoji-choice{width:100%;height:48px;border:0;background:transparent;color:inherit;font-size:25px;cursor:pointer}.ticket-emoji-choice img{width:28px;height:28px;object-fit:contain;vertical-align:middle}.ticket-emoji-fav{position:absolute;right:1px;top:0;border:0;background:transparent;color:#eab308;font-size:19px;cursor:pointer;padding:0 4px;z-index:1}.ticket-emoji-tile.is-selected{outline:2px solid var(--accent,#5865f2)}.ticket-emoji-tile.is-favorite{background:rgba(234,179,8,.12)}.ticket-emoji-tile[hidden]{display:none!important}@media(max-width:420px){.ticket-emoji-grid{gap:4px;padding:5px}.ticket-emoji-tile{min-height:42px}.ticket-emoji-choice{height:42px;font-size:22px}}</style>'
        '<script>(function(){if(window.__ticketEmojiPickerReady)return;window.__ticketEmojiPickerReady=true;document.addEventListener("DOMContentLoaded",function(){const favKey="ironwolf-ticket-emoji-favorites",useKey="ironwolf-ticket-emoji-usage";const read=k=>{try{return JSON.parse(localStorage.getItem(k)||"{}")}catch(e){return {}}};const write=(k,v)=>{try{localStorage.setItem(k,JSON.stringify(v))}catch(e){}};document.querySelectorAll(".ticket-emoji-picker").forEach(root=>{const grid=root.querySelector(".ticket-emoji-grid"),panel=root.querySelector(".ticket-emoji-panel"),hidden=root.querySelector("input[type=hidden]"),preview=root.querySelector(".ticket-emoji-preview-value"),toggle=root.querySelector(".ticket-emoji-toggle"),favButton=root.querySelector(".ticket-emoji-favorites");if(!grid||grid.dataset.ready)return;grid.dataset.ready="1";const fav=read(favKey),usage=read(useKey),tiles=[...grid.children];function showSelected(){const tile=tiles.find(t=>t.dataset.value===hidden.value);if(!hidden.value){preview.textContent="Kein Emoji"}else if(tile){const img=tile.querySelector("img");preview.innerHTML="";if(img){const copy=img.cloneNode();preview.appendChild(copy)}else preview.textContent=tile.dataset.value;preview.title=tile.dataset.label||tile.dataset.value}else{preview.textContent=hidden.value;preview.title=hidden.value}tiles.forEach(t=>t.classList.toggle("is-selected",t.dataset.value===hidden.value))}function sort(){const onlyFav=root.dataset.onlyFavorites==="1";tiles.sort((a,b)=>{const av=a.dataset.value,bv=b.dataset.value;if(onlyFav&&!!fav[av]!==!!fav[bv])return fav[av]?-1:1;return (Number(usage[bv])||0)-(Number(usage[av])||0)});tiles.forEach(tile=>{tile.hidden=onlyFav&&!fav[tile.dataset.value];tile.classList.toggle("is-favorite",!!fav[tile.dataset.value]);const star=tile.querySelector(".ticket-emoji-fav");star.textContent=fav[tile.dataset.value]?"★":"☆";star.title=fav[tile.dataset.value]?"Aus Favoriten entfernen":"Zu Favoriten hinzufügen";grid.appendChild(tile)});showSelected()}toggle.addEventListener("click",()=>{const opening=panel.hidden;panel.hidden=!opening;toggle.setAttribute("aria-expanded",opening?"true":"false");toggle.textContent=opening?"✖ Emoji-Auswahl schließen":"😀 Emoji-Auswahl öffnen"});favButton.addEventListener("click",()=>{root.dataset.onlyFavorites=root.dataset.onlyFavorites==="1"?"0":"1";favButton.setAttribute("aria-pressed",root.dataset.onlyFavorites==="1"?"true":"false");favButton.textContent=root.dataset.onlyFavorites==="1"?"★ Alle Emojis anzeigen":"☆ Favoriten anzeigen";sort()});grid.addEventListener("click",event=>{const star=event.target.closest(".ticket-emoji-fav"),choice=event.target.closest(".ticket-emoji-choice");if(star){event.preventDefault();event.stopPropagation();const tile=star.closest(".ticket-emoji-tile"),value=tile.dataset.value;if(fav[value])delete fav[value];else fav[value]=true;write(favKey,fav);sort();return}if(choice){event.preventDefault();const tile=choice.closest(".ticket-emoji-tile"),value=tile.dataset.value;hidden.value=value;usage[value]=(Number(usage[value])||0)+1;write(useKey,usage);showSelected();panel.hidden=true;toggle.setAttribute("aria-expanded","false");toggle.textContent="😀 Emoji-Auswahl öffnen"}});sort()})})})();</script>'
    )


@app.route("/guild/<guild_id>/tickets", methods=["GET", "POST"])
def guild_tickets(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    panels = cfg.setdefault("ticket_panels", {})
    result_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        panel_key = request.form.get("panel_id", "").strip()
        if request.form.get("action") == "delete_panel":
            panel_to_delete = panels.get(panel_key)
            if not panel_to_delete:
                abort(404, "Ticket-Panel nicht gefunden.")
            old_channel = guild.get_channel(int(panel_to_delete.get("channel_id") or 0))
            old_message_id = panel_to_delete.get("message_id")
            async def delete_ticket_message():
                if not old_message_id or not isinstance(old_channel, discord.TextChannel):
                    return
                try:
                    message = await old_channel.fetch_message(int(old_message_id))
                    await message.delete()
                except discord.NotFound:
                    pass
            try:
                asyncio.run_coroutine_threadsafe(delete_ticket_message(), _bot.loop).result(timeout=20)
                del panels[panel_key]
                _save_json(data_path("config.json"), _config)
                _audit_dashboard_change(guild.id, "Tickets", session.get("user_id"), "Änderung gespeichert")
                return redirect(url_for("guild_tickets", guild_id=gid))
            except Exception as exc:
                result_html = '<div class="notice">⚠️ Löschen fehlgeschlagen: ' + html.escape(str(exc)[:300]) + '</div>'
        submitted_labels = [request.form.get(f"button{i}", "").strip() for i in range(1, 11)]
        if not any(submitted_labels):
            abort(400, "Mindestens ein Button-Label ist erforderlich.")
        if not guild_has_feature(cfg, "ticket") and sum(bool(label) for label in submitted_labels) > 2:
            abort(403, "Im Free-Plan sind bis zu zwei Ticket-Buttons pro Panel erlaubt.")
        if panel_key == "__new__" and not guild_has_feature(cfg, "ticket") and panels:
            abort(403, "Mehrere Ticket-Panels sind Premium. Im Free-Plan kannst du ein Panel mit einem Button verwenden.")
        if panel_key == "__new__":
            panel_key = secrets.token_hex(4)
            while panel_key in panels:
                panel_key = secrets.token_hex(4)
            panel = {"title": "Support-Ticket", "description": "", "labels": ["Allgemeiner Support"], "channel_id": None, "category_id": None, "support_role_id": None}
            panels[panel_key] = panel
        else:
            panel = panels.get(panel_key)
        if not panel:
            abort(404, "Ticket-Panel nicht gefunden.")
        title = request.form.get("title", "").strip()[:256]
        description = request.form.get("description", "").strip()[:4000]
        submitted_labels = [request.form.get(f"button{i}", "").strip()[:80] for i in range(1, 11)]
        submitted_descriptions = [request.form.get(f"button_description{i}", "").strip()[:100] for i in range(1, 11)]
        submitted_emojis = [request.form.get(f"button_emoji{i}", "").strip()[:100] for i in range(1, 11)]
        option_pairs = [
            (label, submitted_descriptions[index], submitted_emojis[index])
            for index, label in enumerate(submitted_labels)
            if label
        ]
        labels = [label for label, _, _ in option_pairs]
        option_descriptions = [description for _, description, _ in option_pairs]
        option_emojis = [emoji for _, _, emoji in option_pairs]
        channel_raw = request.form.get("channel_id", "").strip()
        category_raw = request.form.get("category_id", "").strip()
        role_raw = request.form.get("support_role_id", "").strip()
        priority_role_raw = request.form.get("priority_role_id", "").strip()
        # AI is available only in the selected AI channel, never inside ticket panels.
        ai_support_enabled = False
        if priority_role_raw and not guild_has_feature(cfg, "ticket"):
            abort(403, "Eine Prioritätsrolle ist eine Premium-Funktion.")
        try:
            channel_id = int(channel_raw) if channel_raw else None
            category_id = int(category_raw) if category_raw else None
            support_role_id = int(role_raw) if role_raw else None
            priority_role_id = int(priority_role_raw) if priority_role_raw else None
        except ValueError:
            abort(400, "Ungültige Kanal- oder Rollen-ID.")
        channel = guild.get_channel(channel_id) if channel_id else None
        category = guild.get_channel(category_id) if category_id else None
        support_role = guild.get_role(support_role_id) if support_role_id else None
        priority_role = guild.get_role(priority_role_id) if priority_role_id else None
        if priority_role_id and (priority_role is None or priority_role.is_default() or priority_role.managed):
            abort(400, "Bitte wähle eine gültige, normale Discord-Prioritätsrolle.")
        if not title:
            abort(400, "Der Titel darf nicht leer sein.")
        if not labels:
            abort(400, "Mindestens ein Button-Label ist erforderlich.")
        if not guild_has_feature(cfg, "ticket") and len(labels) > 2:
            abort(403, "Mehrere Ticket-Optionen sind Premium. Im Free-Plan ist eine Option pro Panel verfügbar.")
        display_mode = request.form.get("display_mode", "buttons").strip().lower()
        if display_mode not in {"buttons", "select", "one_button"}:
            abort(400, "Ungültige Darstellung für das Ticket-Panel.")
        if display_mode in {"select", "one_button"} and not guild_has_feature(cfg, "ticket"):
            abort(403, "Dropdown- und One-Button-Modus sind Premium-Funktionen.")
        if not isinstance(channel, discord.TextChannel):
            abort(400, "Bitte wähle einen gültigen Textkanal.")
        if category_id and not isinstance(category, discord.CategoryChannel):
            abort(400, "Bitte wähle eine gültige Ticket-Kategorie.")
        if support_role_id and support_role is None:
            abort(400, "Bitte wähle eine gültige Support role.")
        panel.update({
            "title": title,
            "description": description,
            "labels": labels,
            "option_descriptions": option_descriptions,
            "option_emojis": option_emojis,
            "display_mode": display_mode,
            "channel_id": channel.id,
            "category_id": category.id if category else None,
            "support_role_id": support_role.id if support_role else None,
            "priority_role_id": priority_role.id if priority_role else None,
            "ai_support_enabled": ai_support_enabled,
        })
        if guild_has_feature(cfg, "branding"):
            import re
            color_raw = request.form.get("brand_color", "5865F2").strip().lstrip("#")
            logo_url = request.form.get("brand_logo_url", "").strip()
            if not re.fullmatch(r"[0-9a-fA-F]{6}", color_raw):
                abort(400, "Die Branding-Farbe muss ein 6-stelliger Hex-Farbcode sein.")
            if logo_url and (not logo_url.startswith("https://") or len(logo_url) > 500):
                abort(400, "Das Logo muss eine HTTPS-URL mit höchstens 500 Zeichen sein.")
            panel["brand_color"] = color_raw.upper()
            panel["brand_logo_url"] = logo_url
            uploaded_logo = request.files.get("brand_logo_file")
            if uploaded_logo and uploaded_logo.filename:
                extension = Path(uploaded_logo.filename).suffix.lower()
                if extension not in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
                    abort(400, "Bitte ein Bild im PNG-, JPG-, GIF- oder WEBP-Format hochladen.")
                raw_logo = uploaded_logo.read()
                if not raw_logo or len(raw_logo) > 5 * 1024 * 1024:
                    abort(400, "Das Logo darf nicht leer sein und höchstens 5 MB groß sein.")
                logo_dir = Path(data_path("config.json")).parent / "ticket_logos"
                logo_dir.mkdir(parents=True, exist_ok=True)
                logo_path_saved = logo_dir / f"{guild.id}_{panel_key}{extension}"
                logo_path_saved.write_bytes(raw_logo)
                panel["brand_logo_file"] = str(logo_path_saved)
                panel["brand_logo_filename"] = logo_path_saved.name
            if request.form.get("remove_brand_logo") == "on":
                old_logo = panel.pop("brand_logo_file", None)
                panel.pop("brand_logo_filename", None)
                if old_logo:
                    try:
                        Path(old_logo).unlink(missing_ok=True)
                    except OSError:
                        pass
        async def save_panel_message():
            bot_member = guild.me
            if bot_member is None or not channel.permissions_for(bot_member).send_messages or not channel.permissions_for(bot_member).embed_links:
                raise PermissionError("Der Bot benötigt in diesem Kanal die Rechte „Nachrichten senden“ und „Links einbetten“.")
            view_cls = getattr(sys.modules.get("__main__"), "TicketPanelView", None)
            if view_cls is None:
                view_cls = getattr(sys.modules.get("bot"), "TicketPanelView", None)
            if view_cls is None:
                raise RuntimeError("Die vorhandene TicketPanelView-Klasse konnte nicht gefunden werden; die Panel-Konfiguration wurde noch nicht veröffentlicht.")
            panel_color = panel.get("brand_color", "5865F2") if guild_has_feature(cfg, "branding") else "5865F2"
            try:
                embed_color = discord.Color(int(str(panel_color).lstrip("#"), 16))
            except (TypeError, ValueError):
                embed_color = discord.Color.blurple()
            embed = discord.Embed(title=title, description=description or None, color=embed_color)
            logo_url = panel.get("brand_logo_url", "") if guild_has_feature(cfg, "branding") else ""
            logo_path = Path(panel.get("brand_logo_file", "")) if guild_has_feature(cfg, "branding") and panel.get("brand_logo_file") else None
            logo_path = logo_path if logo_path and logo_path.is_file() else None
            if logo_path:
                embed.set_thumbnail(url=f"attachment://{logo_path.name}")
            elif isinstance(logo_url, str) and logo_url.startswith("https://") and len(logo_url) <= 500:
                embed.set_thumbnail(url=logo_url)
            embed.set_footer(text=f"IronWolf · Created by KingSnowy · Ticket-Panel ID {panel_key}")
            view = view_cls(panel_key, labels, display_mode, option_descriptions, option_emojis)
            old_channel_id = panel.get("channel_id")
            old_message_id = panel.get("message_id")
            # Existing panels with a saved message ID are edited in place when possible.
            if old_message_id and old_channel_id == channel.id:
                try:
                    old_message = await channel.fetch_message(int(old_message_id))
                    if logo_path:
                        await old_message.edit(embed=embed, view=view, attachments=[discord.File(str(logo_path), filename=logo_path.name)])
                    else:
                        await old_message.edit(embed=embed, view=view, attachments=[])
                    return f"Ticket-Panel {panel_key} wurde in #{channel.name} aktualisiert."
                except discord.NotFound:
                    pass
            if logo_path:
                message = await channel.send(embed=embed, view=view, file=discord.File(str(logo_path), filename=logo_path.name), allowed_mentions=discord.AllowedMentions.none())
            else:
                message = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
            panel["message_id"] = message.id
            return f"Ticket-Panel gespeichert und in #{channel.name} veröffentlicht. Nachrichten-ID: {message.id}"
        try:
            result = asyncio.run_coroutine_threadsafe(save_panel_message(), _bot.loop).result(timeout=25)
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "Tickets", session.get("user_id"), "Änderung gespeichert")
            result_html = '<div class="notice">✅ ' + html.escape(result) + '</div>'
        except Exception as exc:
            # Keep configuration only if the panel was successfully published/edited.
            detail = str(exc) or type(exc).__name__
            result_html = '<div class="notice">⚠️ ' + html.escape(detail[:500]) + '</div>'
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Tickets", session.get("user_id"), "Änderung gespeichert")
    channels = _guild_channels(guild)
    categories = [(item.id, item.name) for item in guild.categories]
    roles = _guild_roles(guild)
    def options(items, current, empty_label):
        out = [f'<option value="">{empty_label}</option>']
        for item_id, name in items:
            selected = " selected" if str(item_id) == str(current or "") else ""
            out.append(f'<option value="{item_id}"{selected}>{html.escape(name)}</option>')
        return "".join(out)
    ticket_data = {}
    try:
        with open(data_path("data.json"), "r", encoding="utf-8") as ticket_file:
            ticket_data = json.load(ticket_file)
        if not isinstance(ticket_data, dict):
            ticket_data = {}
    except (OSError, ValueError, TypeError):
        ticket_data = {}
    open_tickets = [
        (str(channel_id), meta) for channel_id, meta in ticket_data.get("tickets", {}).items()
        if isinstance(meta, dict) and str(meta.get("guild_id", guild.id)) == str(guild.id)
    ]
    # Older ticket records do not store guild_id; confirm them against actual channels.
    open_tickets = [(cid, meta) for cid, meta in open_tickets if guild.get_channel(int(cid)) is not None]
    claimed_tickets = sum(1 for _, meta in open_tickets if meta.get("claimed_by"))
    priority_tickets = sum(1 for _, meta in open_tickets if meta.get("priority"))
    closed_history = [
        item for item in ticket_data.get("ticket_history", [])
        if isinstance(item, dict) and str(item.get("guild_id")) == str(guild.id)
    ]
    durations = [item.get("resolution_minutes") for item in closed_history if isinstance(item.get("resolution_minutes"), (int, float))]
    avg_resolution = (sum(durations) / len(durations)) if durations else None
    avg_label = (f"{avg_resolution / 60:.1f} Std." if avg_resolution >= 60 else f"{avg_resolution:.0f} Min.") if avg_resolution is not None else "Noch keine Daten"
    ticket_metrics_html = (
        '<section class="card"><span class="pill">TICKET-ANALYTICS</span><h2>📊 Ticket-Übersicht</h2><div class="grid">'
        '<div class="notice"><small>Offene Tickets</small><h2>' + str(len(open_tickets)) + '</h2></div>'
        '<div class="notice"><small>Übernommen</small><h2>' + str(claimed_tickets) + '</h2></div>'
        '<div class="notice"><small>Hohe Priorität</small><h2>' + str(priority_tickets) + '</h2></div>'
        '<div class="notice"><small>Ø Bearbeitungszeit</small><h2>' + html.escape(avg_label) + '</h2></div>'
        '<div class="notice"><small>Geschlossene Tickets (gespeicherte Historie)</small><h2>' + str(len(closed_history)) + '</h2></div>'
        '</div><p class="muted">Die Historie beginnt mit den neuen Bot-Versionen; ältere Schließungen werden nicht rückwirkend ergänzt.</p></section>'
    )
    closed_history = sorted(closed_history, key=lambda item: str(item.get("closed_at") or item.get("created_at") or ""), reverse=True)
    history_rows = []
    for item in closed_history[:12]:
        ticket_number = html.escape(str(item.get("ticket_number") or "—"))
        label = html.escape(str(item.get("label") or "Support"))
        owner_id = html.escape(str(item.get("owner_id") or "—"))
        closed_by = html.escape(str(item.get("closed_by") or "—"))
        closed_at = html.escape(str(item.get("closed_at") or "Unbekannt")[:16].replace("T", " "))
        duration = item.get("resolution_minutes")
        duration_label = (f"{int(duration)} Min." if duration is not None and duration < 60 else f"{duration / 60:.1f} Std." if isinstance(duration, (int, float)) else "—")
        history_rows.append('<div class="ticket-history-row"><div><strong>#' + ticket_number + ' · ' + label + '</strong><small>Ersteller: ' + owner_id + ' · Geschlossen von: ' + closed_by + '</small></div><div class="ticket-history-meta"><strong>' + html.escape(duration_label) + '</strong><small>' + closed_at + '</small></div></div>')
    history_html = '<section class="card" id="ticket-history"><div class="ticket-section-heading"><div><span class="pill">ARCHIV</span><h2>🗂️ Geschlossene Tickets</h2><p class="muted">Die letzten 12 geschlossenen Tickets auf einen Blick.</p></div><span class="ticket-count">' + str(len(closed_history)) + ' gespeichert</span></div>' + (''.join(history_rows) if history_rows else '<p class="muted">Noch keine geschlossenen Tickets in der gespeicherten Historie.</p>') + '</section>'
    body = (
        '<style>.ticket-nav{position:sticky;top:10px;z-index:5;display:flex;gap:8px;flex-wrap:wrap;padding:12px;margin:14px 0;background:var(--surface,#111827);border:1px solid var(--border,#334155);border-radius:14px}.ticket-nav a{padding:9px 13px;border-radius:9px;background:var(--surface-2,#263244);text-decoration:none;font-weight:600}.ticket-section-heading{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}.ticket-count{font-size:12px;padding:6px 10px;border-radius:99px;background:var(--surface-2,#263244)}.ticket-panel-details{margin:14px 0;border:1px solid var(--border,#334155);border-radius:14px;background:var(--surface,#111827);overflow:hidden}.ticket-panel-details>summary{cursor:pointer;list-style:none;padding:16px;display:flex;justify-content:space-between;align-items:center;gap:12px;font-weight:700}.ticket-panel-details>summary::-webkit-details-marker{display:none}.ticket-panel-details>summary:after{content:"＋";font-size:20px}.ticket-panel-details[open]>summary:after{content:"−"}.ticket-panel-content{padding:0 16px 16px}.ticket-history-row{display:flex;justify-content:space-between;gap:12px;padding:12px 4px;border-bottom:1px solid var(--border,#334155)}.ticket-history-row:last-child{border-bottom:0}.ticket-history-row small{display:block;color:var(--muted,#94a3b8);margin-top:4px;overflow-wrap:anywhere}.ticket-history-meta{text-align:right;white-space:nowrap}@media(max-width:600px){.ticket-history-row{flex-direction:column}.ticket-history-meta{text-align:left}}</style>'
        + ticket_metrics_html
        + '<nav class="ticket-nav"><a href="#ticket-create">＋ Neues Panel</a><a href="#ticket-panels">⚙️ Panel-Einstellungen (' + str(len(panels)) + ')</a><a href="#ticket-history">🗂️ Geschlossene Tickets (' + str(len(closed_history)) + ')</a></nav>'
        + f'<span class="pill">IRONWOLF · TICKET CENTER</span><h1 style="margin-top:12px">🎟️ Ticket-System · {html.escape(guild.name)}</h1>'
        '<p class="muted">Bearbeite Titel, Description, Anfragearten, Ticket-Kategorie und Support role. Im Ticket können Teammitglieder private Notizen speichern; beim Schließen werden Transcript und Bearbeitungszeit protokolliert.</p>'
        '<div class="notice"><strong>Free vs. Premium Ticket-System</strong><br>🆓 <b>Normal:</b> Tickets eröffnen, private Ticket-Kanäle, Support role, Claim/Freigeben und Schließen sowie bis zu zwei Anfrage-Buttons pro Panel. Ein Transcript wird in den Logkanal hochgeladen, wenn er eingerichtet ist.<br>✨ <b>Premium Ticket-System:</b> mehrere konfigurierbare Ticket-Panels, bis zu zehn Anfrage-Buttons oder ein Dropdown-Menü mit bis zu zehn Anfragearten pro Panel, One-Button-Modus mit einem „Open Ticket“-Button und privatem Kategorie-Dropdown, eigenes Panel-Branding (Farbe und Logo), Prioritätsmarkierung für wichtige Tickets und Transcript zusätzlich per DM an den Ticket-Ersteller. Premium-Funktionen benötigen einen verknüpften Premium-Plan oder eine aktive Testphase.</div>'
        + result_html
    )
    body += (
        '<section class="card" id="ticket-create"><details class="ticket-panel-details" open><summary><span>＋ Neues Ticket-Panel erstellen</span><span class="ticket-count">Neues Panel</span></summary><div class="ticket-panel-content">'
        '<p class="muted">Erstellt und veröffentlicht ein neues Ticket-Panel direkt aus dem Dashboard.</p>'
        '<form method="post" enctype="multipart/form-data">' + _csrf_field()
        + '<input type="hidden" name="panel_id" value="__new__">'
        + '<label>Titel</label><input name="title" maxlength="256" required value="Support-Ticket">'
        + '<label>Description</label><textarea name="description" maxlength="4000">Wähle unten die passende Anfrage aus.</textarea>'
        + '<label>Button 1</label><input name="button1" maxlength="80" required value="Allgemeiner Support">'
        + '<label>Emoji für Anfrage 1</label>' + _ticket_emoji_select("button_emoji1", guild=guild) + ''
        + (''.join('<label>Button ' + str(i) + ' (optional)</label><input name="button' + str(i) + '" maxlength="80"><label>Emoji für Anfrage ' + str(i) + '</label>' + _ticket_emoji_select("button_emoji" + str(i), guild=guild) + '' for i in range(2, 3)) + (''.join('<label>Button ' + str(i) + ' (Premium)</label><input disabled placeholder="Button ' + str(i) + ' (Premium)">' for i in range(3, 11)) if not guild_has_feature(cfg, "ticket") else ''.join('<label>Button ' + str(i) + ' (optional)</label><input name="button' + str(i) + '" maxlength="80"><label>Emoji für Anfrage ' + str(i) + '</label>' + _ticket_emoji_select("button_emoji" + str(i), guild=guild) for i in range(3, 11))) + (''.join('<div class="ticket-option-description" hidden><label>Dropdown-Description für Anfrage ' + str(i) + ' (optional)</label><input name="button_description' + str(i) + '" maxlength="100" placeholder="Kurze Erklärung für diese Anfrageart"></div>' for i in range(1, 11)) if guild_has_feature(cfg, "ticket") else '<p class="muted">Bis zu zwei Buttons sind im Free-Plan enthalten. Dropdowns sind Premium.</p>'))
        + (('<label>Darstellung (Premium)</label><select name="display_mode" class="ticket-display-mode"><option value="buttons">Buttons (bis zu 10)</option><option value="select">Dropdown-Menü (bis zu 10 Optionen)</option><option value="one_button">One Button – Open Ticket + privates Kategorie-Dropdown</option></select>') if guild_has_feature(cfg, "ticket") else '<div style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong><select disabled><option>Dropdown / mehrere Buttons</option></select></div>')
        + '<p class="muted">Im Free-Plan sind bis zu zwei Anfrage-Buttons pro Panel verfügbar. Premium kann bis zu zehn Anfragearten als Buttons oder über ein Dropdown anbieten. Im One-Button-Modus erscheint nur „Open Ticket“; das Kategorie-Dropdown wird dem Nutzer anschließend privat angezeigt.</p>'
        + '<script>(function(){const form=document.currentScript.closest("form");if(!form)return;const mode=form.querySelector(".ticket-display-mode");const fields=form.querySelectorAll(".ticket-option-description");function sync(){fields.forEach(el=>{el.hidden=!mode||!["select","one_button"].includes(mode.value);});}if(mode){mode.addEventListener("change",sync);sync();}})();</script>'
        + '<label>Panel-Kanal</label><select name="channel_id" required>' + options(channels, None, "— Textkanal auswählen —") + '</select>'
        + '<label>Ticket-Kategorie (optional)</label><select name="category_id">' + options(categories, None, "— Standard-Kategorie verwenden —") + '</select>'
        + '<label>Support-Rolle (optional)</label><select name="support_role_id">' + options(roles, None, "— Standard-Support-Rolle verwenden —") + '</select>'

        + (('<label>Premium-Prioritätsrolle</label><select name="priority_role_id">' + options(roles, None, "— Keine Prioritätsrolle —") + '</select>') if guild_has_feature(cfg, "ticket") else '<div style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong><select disabled><option>Prioritätsrolle</option></select></div>')
        + '<button type="submit">Ticket-Panel erstellen und veröffentlichen</button></form></div></details></section>'
    )
    body += '<section id="ticket-panels" class="card"><div class="ticket-section-heading"><div><h2>⚙️ Bestehende Ticket-Panels</h2><p class="muted">Jedes Panel lässt sich einzeln öffnen und bearbeiten.</p></div><span class="ticket-count">' + str(len(panels)) + ' Panels</span></div>'
    if not panels:
        body += '<div class="notice">Für diesen Server sind noch keine Ticket-Panels gespeichert. Nutze das Formular „Neues Ticket-Panel erstellen“ oben, um eines direkt hier anzulegen.</div>'
    for panel_key, panel in sorted(panels.items(), key=lambda pair: pair[0]):
        labels = list(panel.get("labels", []))[:10]
        option_descriptions = panel.get("option_descriptions", [])
        if not isinstance(option_descriptions, list):
            option_descriptions = []
        button_fields = ""
        option_emojis = panel.get("option_emojis", [])
        if not isinstance(option_emojis, list):
            option_emojis = []
        for i in range(1, 11):
            value = labels[i-1] if len(labels) >= i else ""
            option_description = option_descriptions[i-1] if len(option_descriptions) >= i else ""
            option_emoji = option_emojis[i-1] if len(option_emojis) >= i else ""
            if i > 2 and not guild_has_feature(cfg, "ticket"):
                button_fields += '<div style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong>'
                button_fields += f'<label>Button {i} (Premium)</label><input disabled type="text" value="{html.escape(str(value), quote=True)}">'
                button_fields += f'<div class="ticket-option-description" hidden><label>Dropdown-Description (Premium)</label><input disabled type="text" value="{html.escape(str(option_description), quote=True)}"></div></div>'
            else:
                button_fields += f'<label>Button {i} ' + ('(erforderlich)' if i == 1 else '(optional)') + f'</label><input type="text" name="button{i}" maxlength="80" value="{html.escape(str(value), quote=True)}" placeholder="z. B. Allgemeiner Support">'
                button_fields += f'<label>Emoji für Anfrage {i}</label>' + _ticket_emoji_select(f"button_emoji{i}", option_emoji, guild=guild)
                button_fields += f'<div class="ticket-option-description" hidden><label>Dropdown-Description für Anfrage {i} (optional)</label><input type="text" name="button_description{i}" maxlength="100" value="{html.escape(str(option_description), quote=True)}" placeholder="Kurze Erklärung für diese Anfrageart"></div>'
        panel_summary = html.escape(str(panel.get("title", "Support-Ticket")))
        panel_channel = guild.get_channel(int(panel.get("channel_id") or 0))
        panel_channel_label = ('#' + panel_channel.name) if panel_channel else 'Kein Kanal ausgewählt'
        body += (
            '<details class="ticket-panel-details"><summary><span>🎫 ' + panel_summary + '</span><span class="ticket-count">' + html.escape(panel_channel_label) + ' · ID ' + html.escape(str(panel_key)) + '</span></summary><div class="ticket-panel-content"><span class="pill">PANEL-ID ' + html.escape(str(panel_key)) + '</span>'
            '<form method="post" enctype="multipart/form-data">' + _csrf_field() + '<input type="hidden" name="panel_id" value="' + html.escape(str(panel_key), quote=True) + '">'
            '<label>Titel</label><input type="text" name="title" maxlength="256" required value="' + html.escape(str(panel.get("title", "Support-Ticket")), quote=True) + '">'
            '<label>Description</label><textarea name="description" maxlength="4000">' + html.escape(str(panel.get("description", ""))) + '</textarea>'
            + button_fields
            + (('<label>Darstellung (Premium)</label><select name="display_mode" class="ticket-display-mode"><option value="buttons"' + (' selected' if panel.get("display_mode", "buttons") == "buttons" else '') + '>Buttons (bis zu 10)</option><option value="select"' + (' selected' if panel.get("display_mode") == "select" else '') + '>Dropdown-Menü (bis zu 10 Optionen)</option><option value="one_button"' + (' selected' if panel.get("display_mode") == "one_button" else '') + '>One Button – Open Ticket + privates Kategorie-Dropdown</option></select>') if guild_has_feature(cfg, "ticket") else '<div style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong><select disabled><option>Mehrere Buttons / Dropdown</option></select></div>')
            + '<label>Panel-Kanal</label><select name="channel_id" required>' + options(channels, panel.get("channel_id"), "— Textkanal auswählen —") + '</select>'
            + '<label>Ticket-Kategorie (optional)</label><select name="category_id">' + options(categories, panel.get("category_id"), "— Standard-Kategorie verwenden —") + '</select>'
            + '<label>Support role (optional)</label><select name="support_role_id">' + options(roles, panel.get("support_role_id"), "— Standard-Support role verwenden —") + '</select>'

            + (('<label>✨ Premium-Prioritätsrolle (wird im Ticket erwähnt und erhält Zugriff)</label><select name="priority_role_id">' + options(roles, panel.get("priority_role_id"), "— Keine Prioritätsrolle —") + '</select>') if guild_has_feature(cfg, "ticket") else '<div style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong><select disabled><option>Prioritätsrolle</option></select></div>')
            + '<script>(function(){const form=document.currentScript.closest("form");if(!form)return;const mode=form.querySelector(".ticket-display-mode");const fields=form.querySelectorAll(".ticket-option-description");function sync(){fields.forEach(el=>{el.hidden=!mode||!["select","one_button"].includes(mode.value);});}if(mode){mode.addEventListener("change",sync);sync();}})();</script>'
            + ('<h3>✨ Custom Branding</h3><label>Embed-Farbe</label><div style="display:flex;gap:12px;align-items:center"><input type="color" name="brand_color_picker" value="#' + html.escape(str(panel.get("brand_color", "5865F2")).lstrip("#"), quote=True) + '" oninput="this.form.brand_color.value=this.value.slice(1)" style="width:64px;height:48px;padding:3px"><input name="brand_color" maxlength="6" pattern="[0-9a-fA-F]{6}" value="' + html.escape(str(panel.get("brand_color", "5865F2")).lstrip("#"), quote=True) + '" oninput="this.form.brand_color_picker.value=\'#\'+this.value" placeholder="5865F2"></div><label>Logo vom Computer hochladen (PNG, JPG, GIF, WEBP; max. 5 MB)</label><input type="file" name="brand_logo_file" accept="image/png,image/jpeg,image/gif,image/webp"><small>' + ('Aktuelles Logo: ' + html.escape(str(panel.get("brand_logo_filename", "hochgeladen")), quote=True) if panel.get("brand_logo_file") else 'Noch kein hochgeladenes Logo.') + '</small><label>Alternativ Logo-URL (HTTPS, optional)</label><input name="brand_logo_url" type="url" maxlength="500" value="' + html.escape(str(panel.get("brand_logo_url", "")), quote=True) + '"><div class="check"><input type="checkbox" name="remove_brand_logo" id="remove-logo-' + html.escape(str(panel_key), quote=True) + '"><label for="remove-logo-' + html.escape(str(panel_key), quote=True) + '">Hochgeladenes Logo entfernen</label></div>' if guild_has_feature(cfg, "branding") else '<h3>🔒 Premium Funktion</h3><p class="muted">Custom Branding ist gesperrt. Verknüpfe Premium mit diesem Server, um Farbe und Logo bearbeiten zu können.</p><fieldset disabled style="opacity:.55"><label>Embed-Farbe</label><input value="5865F2"><label>Logo-URL</label><input value="Premium erforderlich"></fieldset>')
            + '<button type="submit">Panel speichern und veröffentlichen</button></form><form method="post" onsubmit="return confirm(\'Dieses Ticket-Panel und seine Nachricht wirklich löschen?\')">' + _csrf_field() + '<input type="hidden" name="panel_id" value="' + html.escape(str(panel_key), quote=True) + '"><input type="hidden" name="action" value="delete_panel"><button type="submit" class="secondary">🗑️ Panel und Nachricht löschen</button></form></div></details>'
        )
    body += '</section>' + history_html
    body += f'<p><a class="button secondary" href="/guild/{gid}">← Zur Serververwaltung</a></p>'
    return _render(guild.name + " · Ticket-System", body)


@app.route("/guild/<guild_id>/applications", methods=["GET", "POST"])
def guild_applications(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    actor = guild.get_member(int(session.get("user_id", "0")))
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst Administrator- oder Server-verwalten-Rechte.")
        action = request.form.get("action", "").strip()
        if action == "update_application_button":
            panel_id = request.form.get("panel_id", "").strip()
            button_label = request.form.get("button_label", "").strip()
            if not panel_id.isdigit() or not button_label or len(button_label) > 80:
                abort(400, "Bitte gib einen Button-Namen mit 1 bis 80 Zeichen ein.")
            cog = _bot.get_cog("Applications") if _bot else None
            if cog is None or not hasattr(cog, "dashboard_update_button_label"):
                abort(503, "Das Bewerbungssystem ist gerade nicht verfügbar.")
            future = asyncio.run_coroutine_threadsafe(
                cog.dashboard_update_button_label(guild.id, panel_id, button_label), _bot.loop
            )
            try:
                future.result(timeout=30)
            except Exception as exc:
                return _render("Button konnte nicht aktualisiert werden",
                    '<section class="card"><h2>Button konnte nicht aktualisiert werden</h2><p>'
                    + html.escape(str(exc)[:400]) + '</p><a class="button secondary" href="/guild/' + gid + '/applications">Zurück</a></section>', 400)
            return redirect(url_for("guild_applications", guild_id=gid, saved_button="1"))
        server_cfg = _guild_config(guild.id)
        ai_estimate_enabled = request.form.get("application_ai_estimate_enabled") == "on"
        ai_estimate_premium = guild_has_feature(server_cfg, "application_ai_estimate")
        if ai_estimate_enabled and not ai_estimate_premium:
            abort(403, "Die KI-gestützte Bewerbungsanalyse ist eine Premium-Funktion.")
        server_cfg["application_ai_estimate_enabled"] = ai_estimate_enabled
        _save_json(data_path("config.json"), _config)
        def selected_id(field, allowed_ids, label, optional=False):
            value = request.form.get(field, "").strip()
            if optional and not value:
                return None
            if not value.isdigit() or int(value) not in allowed_ids:
                abort(400, label + ": Bitte eine gültige Auswahl treffen.")
            return int(value)
        channel_ids = {channel.id for channel in guild.text_channels}
        role_ids = {role.id for role in guild.roles if not role.is_default() and not role.managed}
        panel_channel_id = selected_id("panel_channel_id", channel_ids, "Panel-Kanal")
        panel_name = request.form.get("panel_name", "").strip()[:80] or request.form.get("panel_title", "").strip()[:80] or "Bewerbung"
        button_label = request.form.get("button_label", "").strip()[:80] or ("Application start" if guild.id == 1561027077984227371 else "Bewerben")
        settings_for_limit = {}
        try:
            saved_config_for_limit = json.loads(data_path("applications_config.json").read_text(encoding="utf-8"))
            settings_for_limit = saved_config_for_limit.get("guilds", {}).get(gid, {})
        except (OSError, ValueError, AttributeError):
            pass
        existing_panels = settings_for_limit.get("panels", {}) if isinstance(settings_for_limit, dict) else {}
        legacy_exists = not existing_panels and any(key in settings_for_limit for key in ("panel_channel_id", "review_channel_id", "questions"))
        panel_count = len(existing_panels) if existing_panels else (1 if legacy_exists else 0)
        premium_enabled = guild_has_feature(_guild_config(guild.id), "applications")
        if panel_count >= 1 and not premium_enabled:
            abort(403, "Mehrere Bewerbungs-Panels sind eine Premium Funktion. Im Free-Plan ist ein Bewerbungs-Panel verfügbar.")
        review_channel_id = selected_id("review_channel_id", channel_ids, "Prüfkanal")
        log_channel_id = selected_id("log_channel_id", channel_ids, "Protokollkanal")
        review_role_id = selected_id("review_role_id", role_ids, "Prüfrolle", optional=True)
        ping_role_id = selected_id("ping_role_id", role_ids, "Ping-Rolle", optional=True)
        title = request.form.get("panel_title", "").strip()
        description = request.form.get("panel_description", "").strip()
        questions = [line.strip() for line in request.form.get("questions", "").splitlines() if line.strip()]
        if not title or len(title) > 256 or len(description) > 4000:
            abort(400, "Bitte gib einen Titel ein (max. 256 Zeichen) und halte die Description unter 4000 Zeichen.")
        if not questions or (len(questions) > 10 and not premium_enabled) or any(len(question) > 200 for question in questions):
            if not premium_enabled and len(questions) > 10:
                abort(403, "Im Free-Plan sind maximal 10 Bewerbungsfragen möglich. Premium schaltet unbegrenzt viele Fragen frei.")
            abort(400, "Bitte gib mindestens eine Frage ein; jede Frage darf maximal 200 Zeichen lang sein.")
        cog = _bot.get_cog("Applications") if _bot else None
        if cog is None or not hasattr(cog, "dashboard_create_panel"):
            abort(503, "Das Bewerbungssystem ist gerade nicht verfügbar. Bitte prüfe die Railway-Logs.")
        panel_channel = guild.get_channel(panel_channel_id)
        bot_member = guild.me
        if panel_channel is not None and bot_member is not None:
            channel_permissions = panel_channel.permissions_for(bot_member)
            missing_permissions = []
            if not channel_permissions.send_messages:
                missing_permissions.append("Nachrichten senden")
            if not channel_permissions.embed_links:
                missing_permissions.append("Links einbetten")
            if missing_permissions:
                return _render(
                    "Bewerbungs-Panel nicht veröffentlicht",
                    '<section class="card"><h1>Discord-Berechtigungen fehlen</h1><p>Gib dem Bot im ausgewählten Panel-Kanal diese Berechtigungen: '
                    + html.escape(", ".join(missing_permissions))
                    + '.</p><a class="button secondary" href="/guild/' + gid + '/applications">Zurück</a></section>',
                    403,
                )
        try:
            create_panel = cog.dashboard_create_panel
            # Keep the dashboard compatible with an older Applications cog during
            # rolling/stale deployments: pass only optional arguments supported by
            # the method version currently loaded in the bot process.
            supported_parameters = inspect.signature(create_panel).parameters
            panel_kwargs = {
                name: value
                for name, value in (
                    ("review_role_id", review_role_id),
                    ("ping_role_id", ping_role_id),
                    ("panel_name", panel_name),
                    ("button_label", button_label),
                )
                if name in supported_parameters
            }
            panel_coro = create_panel(
                guild.id,
                panel_channel_id,
                review_channel_id,
                log_channel_id,
                title,
                description,
                questions,
                **panel_kwargs,
            )
            future = asyncio.run_coroutine_threadsafe(panel_coro, _bot.loop)
            result_message = future.result(timeout=60)
        except Exception as exc:
            detail = "{}: {}".format(type(exc).__name__, str(exc)[:500])
            print("[DASHBOARD APPLICATIONS] Panel creation failed: {}".format(detail), flush=True)
            return _render(
                "Bewerbungs-Panel fehlgeschlagen",
                '<section class="card"><h1>Panel konnte nicht veröffentlicht werden</h1><p>Technischer Fehler: <code>'
                + html.escape(detail)
                + '</code></p><p>Prüfe die Railway-Logs nach <code>[DASHBOARD APPLICATIONS] Panel creation failed</code>. '
                'Wenn der Fehler von Discord kommt, kontrolliere die Berechtigungen in Panel-, Prüf- und Protokollkanal.</p>'
                '<a class="button secondary" href="/guild/' + gid + '/applications">Zurück zu Bewerbungen</a></section>',
                502,
            )
        _audit_dashboard_change(guild.id, "Bewerbungs-Panel", session.get("user_id"), "Panel in Kanal {} mit {} Fragen veröffentlicht".format(panel_channel_id, len(questions)))
        return redirect(url_for("guild_applications", guild_id=gid, saved="1"))

    settings = {}
    try:
        saved_config = json.loads(data_path("applications_config.json").read_text(encoding="utf-8"))
        settings = saved_config.get("guilds", {}).get(gid, {})
    except (OSError, ValueError, AttributeError):
        pass
    def channel_options(field):
        current = str(settings.get(field) or "")
        result = '<option value="">— Kanal auswählen —</option>'
        for channel in sorted(guild.text_channels, key=lambda item: item.name.lower()):
            selected = " selected" if str(channel.id) == current else ""
            result += '<option value="{}"{}>#{}</option>'.format(channel.id, selected, html.escape(channel.name))
        return result
    def role_options(field):
        current = str(settings.get(field) or "")
        result = '<option value="">— Keine —</option>'
        for role in sorted(_guild_roles(guild), key=lambda item: item[1].lower()):
            selected = " selected" if str(role[0]) == current else ""
            result += '<option value="{}"{}>{}</option>'.format(role[0], selected, html.escape(role[1]))
        return result
    questions = settings.get("questions") or ["Wie lautet dein RP-Name?", "Wie lautet dein Roblox-Name?", "Wie alt bist du (OOC)?", "Welche Erfahrung bringst du mit?", "Warum möchtest du beitreten?"]
    panels = settings.get("panels", {}) if isinstance(settings, dict) else {}
    legacy_exists = not panels and any(key in settings for key in ("panel_channel_id", "review_channel_id", "questions"))
    panel_count = len(panels) if panels else (1 if legacy_exists else 0)
    premium_enabled = guild_has_feature(_guild_config(guild.id), "applications")
    ai_estimate_premium = guild_has_feature(_guild_config(guild.id), "application_ai_estimate")
    ai_estimate_checked = bool(_guild_config(guild.id).get("application_ai_estimate_enabled")) and ai_estimate_premium
    body = '<span class="pill">IRONWOLF · BEWERBUNGEN</span><h1 style="margin-top:12px">📝 Bewerbungen verwalten</h1><p class="muted">Erstelle unbegrenzt viele getrennte Bewerbungs-Panels mit eigenen Fragen und Kanälen.</p><div class="notice">Enablede Panels: {} · {}</div>'.format(panel_count, "Premium" if premium_enabled else "Free")
    body += ('<p style="margin:16px 0"><a class="button" href="#application-create-form" style="display:inline-flex;align-items:center;gap:8px;font-size:16px">＋ Weitere Bewerbung hinzufügen</a></p>' if premium_enabled or panel_count == 0 else '<p style="margin:16px 0;opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion</strong><br>Weitere Bewerbungs-Panels sind nur mit Premium verfügbar.</p>')
    if request.args.get("saved") == "1":
        body += '<div class="notice">✅ Bewerbungs-Panel wurde veröffentlicht und die Einstellungen gespeichert.</div>'
    body += '<section class="card"><h2>🤖 KI-gestützte Bewerbungsanalyse</h2><p class="muted">Schätzt bei neuen Bewerbungen, wie stark der Schreibstil Merkmale aufweist, die manchmal mit KI-Unterstützung verbunden sind. Es ist kein zuverlässiger KI-Detektor.</p>' + ('<label class="check"><input type="checkbox" form="application-create-form" name="application_ai_estimate_enabled" value="on"' + (' checked' if ai_estimate_checked else '') + '> KI-Schätzung aktivieren (Premium)</label>' if ai_estimate_premium else '<div class="notice">🔒 Premium-Funktion · Mit Premium kannst du die KI-gestützte Bewerbungsanalyse hier aktivieren.</div>') + '<p class="muted">⚠️ Die Schätzung kann falsch sein und beweist nicht, ob KI verwendet wurde. Sie darf niemals allein über Annahme oder Ablehnung entscheiden.</p></section>'
    body += '<form id="application-create-form" method="post">' + _csrf_field() + ('<fieldset disabled style="opacity:.48;filter:grayscale(1)"><strong>🔒 Premium Funktion · Free-Plan-Limit erreicht</strong>' if not premium_enabled and panel_count >= 1 else '') + '<div class="grid"><section class="card"><h2>Panel gestalten</h2><label for="panel_name">Interner Panel-Name</label><input id="panel_name" name="panel_name" maxlength="80" required value="Bewerbung"><label for="panel_title">Titel</label><input id="panel_title" name="panel_title" maxlength="256" required value="' + html.escape(str(settings.get("panel_title") or "🐺 IronWolf – Bewerbungen"), quote=True) + '"><label for="button_label">Button-Name</label><input id="button_label" name="button_label" maxlength="80" required value="Bewerben"><label for="panel_description">Description</label><textarea id="panel_description" name="panel_description" rows="5" maxlength="4000">' + html.escape(str(settings.get("panel_description") or "Du möchtest dich bewerben? Klicke auf den Button. Die Fragen werden dir in mehreren Schritten angezeigt.")) + '</textarea><label for="questions">Bewerbungsfragen (eine pro Zeile · Free: max. 10 · Premium: unbegrenzt)</label><textarea id="questions" name="questions" rows="8" required>' + html.escape("\n".join(str(q) for q in questions)) + '</textarea></section><section class="card"><h2>Discord-Kanäle</h2><label for="panel_channel_id">Öffentlicher Panel-Kanal</label><select id="panel_channel_id" name="panel_channel_id" required>' + channel_options("panel_channel_id") + '</select><label for="review_channel_id">Privater Bewerbungs-Prüfkanal</label><select id="review_channel_id" name="review_channel_id" required>' + channel_options("review_channel_id") + '</select><label for="log_channel_id">Protokoll-Kanal</label><select id="log_channel_id" name="log_channel_id" required>' + channel_options("log_channel_id") + '</select><label for="review_role_id">Rolle, die Bewerbungen bearbeiten darf (optional)</label><select id="review_role_id" name="review_role_id">' + role_options("review_role_id") + '</select><label for="ping_role_id">Rolle bei neuen Bewerbungen anpingen (optional)</label><select id="ping_role_id" name="ping_role_id">' + role_options("ping_role_id") + '</select><p class="muted">Mit Administrator- oder Server-verwalten-Rechten kann man Bewerbungen ebenfalls bearbeiten.</p></section></div><button type="submit">💾 Speichern und Bewerbungs-Panel veröffentlichen</button> <a class="button secondary" href="/guild/' + gid + '">Zur Serverübersicht</a>' + ('</fieldset>' if not premium_enabled and panel_count >= 1 else '') + '</form>'
    if request.args.get("saved_button") == "1":
        body += '<div class="notice">✅ Button-Name wurde gespeichert und direkt auf Discord aktualisiert.</div>'
    if panels:
        body += '<section class="card"><h2>🖊️ Namen veröffentlichter Bewerbungs-Buttons ändern</h2><p class="muted">Ändere den Text direkt auf dem bereits veröffentlichten Discord-Panel – du musst kein neues Panel erstellen.</p>'
        for panel_key, panel in panels.items():
            current_label = str(panel.get("button_label") or "Start application")
            body += '<form method="post" style="border-top:1px solid var(--border);padding-top:14px;margin-top:14px">' + _csrf_field() + '<input type="hidden" name="action" value="update_application_button"><input type="hidden" name="panel_id" value="' + html.escape(str(panel_key), quote=True) + '"><strong>' + html.escape(str(panel.get("panel_name") or "Bewerbung")) + '</strong><label for="application-button-' + html.escape(str(panel_key), quote=True) + '">Button-Name</label><input id="application-button-' + html.escape(str(panel_key), quote=True) + '" name="button_label" maxlength="80" required value="' + html.escape(current_label, quote=True) + '"><button type="submit">💾 Button-Namen speichern</button></form>'
        body += '</section>'
    return _render(guild.name + " · Bewerbungen", body)


@app.route("/guild/<guild_id>/commands", methods=["GET", "POST"])
def guild_commands(guild_id):
    """Manage only the ! and . prefix variants; slash commands stay enabled."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    cfg = _guild_config(guild.id)
    disabled = set(cfg.get("disabled_commands", []))
    records = []
    seen = set()
    hidden_server_builders = {"theislebau", "serverbau", "serverRPbau".casefold(), "developerbuild", "filmserver"}
    for command in _bot.walk_commands():
        if command.hidden or command.name == "help" or command.name.casefold() in hidden_server_builders:
            continue
        name = command.qualified_name
        for prefix in ("!", "."):
            key = "prefix:" + prefix + name
            if key in seen:
                continue
            seen.add(key)
            records.append((key, prefix + name, key not in disabled))
    records.sort(key=lambda row: row[1].casefold())
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF validation failed. Reload the page.")
        actor_id = str(session.get("user_id", ""))
        actor = guild.get_member(int(actor_id)) if actor_id.isdigit() else None
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Administrator or Manage Server permission is required.")
        mode = request.form.get("mode", "")
        selected = request.form.getlist("command_keys")
        valid = {row[0] for row in records}
        if mode == "all_on":
            disabled = {key for key in disabled if not key.startswith(("prefix:!", "prefix:."))}
        elif mode == "all_off":
            disabled.update(valid)
        elif mode in {"enable", "disable"}:
            if any(key not in valid for key in selected):
                abort(400, "Invalid prefix command selection.")
            if mode == "enable":
                disabled.difference_update(selected)
            else:
                disabled.update(selected)
        else:
            abort(400, "Unknown command setting.")
        cfg["disabled_commands"] = sorted(disabled)
        _save_json(data_path("config.json"), _config)
        _audit_dashboard_change(guild.id, "Prefix Commands", actor_id, mode + " " + str(len(selected)) + " commands")
        return redirect(url_for("guild_commands", guild_id=gid, saved="1"))
    body = '<section class="card"><h1>Prefix Commands</h1><p class="muted">Hier kannst du ausschließlich !- und .-Befehle verwalten. Slash-Befehle (/) bleiben immer aktiv.</p>'
    if request.args.get("saved"):
        body += '<div class="notice">Einstellungen gespeichert.</div>'
    body += '<form method="post">' + _csrf_field()
    body += '<button name="mode" value="all_on" type="submit">Alle !- und .-Befehle einschalten</button> '
    body += '<button class="danger" name="mode" value="all_off" type="submit">Alle !- und .-Befehle ausschalten</button></form>'
    body += '<form method="post">' + _csrf_field()
    for key, name, enabled in records:
        checked = " checked" if enabled else ""
        body += '<label class="role-option"><input type="checkbox" name="command_keys" value="' + html.escape(key) + '"' + checked + '> ' + html.escape(name) + (' <span class="muted">ON</span>' if enabled else ' <span class="muted">OFF</span>') + '</label>'
    body += '<button name="mode" value="enable" type="submit">Ausgewählte einschalten</button> <button class="danger" name="mode" value="disable" type="submit">Ausgewählte ausschalten</button></form>'
    body += '<p><a href="/guild/' + gid + '">← Zur Serverübersicht</a></p></section>'
    return _render(guild.name + " · Prefix Commands", body)


@app.route("/guild/<guild_id>/actions", methods=["GET", "POST"])
def guild_actions(guild_id):
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    gid = str(guild.id)
    result_html = ""
    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        # Check the actual Discord member permissions as well as OAuth guild access.
        actor = guild.get_member(int(session.get("user_id", "0")))
        if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
            abort(403, "Du brauchst auf diesem Server Administrator- oder Server-verwalten-Rechte.")
        action = request.form.get("action", "").strip()
        channel_id = request.form.get("channel_id", "").strip()
        target_id = request.form.get("target_id", "").strip()
        reason = request.form.get("reason", "").strip()[:400]
        content = request.form.get("message", "").strip()
        confirm = request.form.get("confirm", "").strip()
        amount_raw = request.form.get("amount", "10")
        minutes_raw = request.form.get("minutes", "10")
        try:
            channel = guild.get_channel(int(channel_id)) if channel_id else None
            target = guild.get_member(int(target_id)) if target_id else None
        except ValueError:
            abort(400, "Ungültige Kanal- oder Mitglieder-ID.")
        async def execute_action():
            bot_member = guild.me
            if bot_member is None:
                raise PermissionError("Der Bot ist nicht als Mitglied auf diesem Server verfügbar.")
            if action == "announce":
                if not isinstance(channel, discord.TextChannel):
                    raise ValueError("Bitte wähle einen gültigen Textkanal.")
                if not channel.permissions_for(bot_member).send_messages:
                    raise PermissionError("Der Bot darf in diesem Kanal keine Nachrichten senden.")
                if not content or len(content) > 2000:
                    raise ValueError("Die Nachricht muss zwischen 1 und 2000 Zeichen lang sein.")
                if not channel.permissions_for(actor).send_messages:
                    raise PermissionError("Du darfst in diesem Kanal keine Nachrichten senden.")
                await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
                return f"Nachricht wurde in #{channel.name} gesendet."
            if action == "purge":
                if not isinstance(channel, discord.TextChannel):
                    raise ValueError("Bitte wähle einen gültigen Textkanal.")
                if not actor.guild_permissions.manage_messages or not channel.permissions_for(bot_member).manage_messages:
                    raise PermissionError("Du und der Bot benötigen „Nachrichten verwalten“.")
                if confirm != "LOESCHEN":
                    raise ValueError("Zum Bestätigen musst du LOESCHEN in das Bestätigungsfeld schreiben.")
                try:
                    amount = int(amount_raw)
                except ValueError:
                    raise ValueError("Die Anzahl muss eine Zahl sein.")
                if not 1 <= amount <= 100:
                    raise ValueError("Du kannst zwischen 1 und 100 Nachrichten auf einmal löschen.")
                deleted = await channel.purge(limit=amount, reason=reason or f"Dashboard-Aktion durch {actor} ({actor.id})")
                return f"{len(deleted)} Nachrichten in #{channel.name} gelöscht."
            if action in {"timeout", "kick", "ban"}:
                if target is None:
                    raise ValueError("Mitglied nicht gefunden. Gib eine gültige Mitglieder-ID an.")
                if target.id == actor.id or target.id == guild.owner_id:
                    raise PermissionError("Du kannst dich selbst oder den Serverinhaber nicht moderieren.")
                if target.top_role >= actor.top_role and actor.id != guild.owner_id:
                    raise PermissionError("Deine höchste Rolle muss über der Zielrolle liegen.")
                if target.top_role >= bot_member.top_role:
                    raise PermissionError("Die höchste Rolle des Bots muss über der Zielrolle liegen.")
                audit_reason = reason or f"Dashboard-Aktion durch {actor} ({actor.id})"
                if action == "timeout":
                    if not actor.guild_permissions.moderate_members or not bot_member.guild_permissions.moderate_members:
                        raise PermissionError("Du und der Bot benötigen „Mitglieder moderieren“.")
                    try:
                        minutes = int(minutes_raw)
                    except ValueError:
                        raise ValueError("Die Dauer muss eine Zahl sein.")
                    if not 1 <= minutes <= 40320:
                        raise ValueError("Die Timeout-Dauer muss zwischen 1 Minute und 28 Tagen liegen.")
                    await target.timeout(discord.utils.utcnow() + __import__("datetime").timedelta(minutes=minutes), reason=audit_reason)
                    return f"{target} wurde für {minutes} Minuten timeoutet."
                if confirm != ("KICK" if action == "kick" else "BAN"):
                    raise ValueError(f"Zur Bestätigung musst du {('KICK' if action == 'kick' else 'BAN')} eingeben.")
                if action == "kick":
                    if not actor.guild_permissions.kick_members or not bot_member.guild_permissions.kick_members:
                        raise PermissionError("Du und der Bot benötigen „Mitglieder kicken“.")
                    await target.kick(reason=audit_reason)
                    return f"{target} wurde vom Server gekickt."
                if not actor.guild_permissions.ban_members or not bot_member.guild_permissions.ban_members:
                    raise PermissionError("Du und der Bot benötigen „Mitglieder bannen“.")
                await target.ban(reason=audit_reason, delete_message_seconds=0)
                return f"{target} wurde vom Server gebannt."
            raise ValueError("Unbekannte Aktion.")
        try:
            future = asyncio.run_coroutine_threadsafe(execute_action(), _bot.loop)
            result = future.result(timeout=25)
            result_html = '<div class="notice">✅ ' + html.escape(str(result)) + '</div>'
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            result_html = '<div class="notice">⚠️ ' + html.escape(detail[:500]) + '</div>'
    channels = _guild_channels(guild)
    channel_options = '<option value="">— Textkanal auswählen —</option>' + ''.join(
        f'<option value="{cid}">{html.escape(name)}</option>' for cid, name in channels
    )
    csrf = _csrf_field()
    base = f'<input type="hidden" name="guild_id" value="{gid}">{csrf}'
    announcement = (
        '<section class="card"><h2>📣 Nachricht senden</h2><p>Sendet eine Nachricht ohne automatische @everyone- oder Rollen-Erwähnungen.</p>'
        f'<form method="post">{base}<input type="hidden" name="action" value="announce">'
        f'<label>Kanal</label><select name="channel_id" required>{channel_options}</select>'
        '<label>Nachricht (max. 2000 Zeichen)</label><textarea name="message" maxlength="2000" required></textarea>'
        '<button type="submit">Nachricht senden</button></form></section>'
    )
    moderation = (
        '<section class="card"><h2>🛡️ Mitglieder moderieren</h2><p>Mitglieder-ID verwenden. Kick und Ban verlangen eine zusätzliche Bestätigung.</p>'
        f'<form method="post">{base}<input type="hidden" name="action" value="timeout">'
        '<label>Mitglieder-ID für Timeout</label><input type="text" name="target_id" inputmode="numeric" required>'
        '<label>Dauer in Minuten (1–40320)</label><input type="text" name="minutes" value="10" inputmode="numeric" required>'
        '<label>Grund (optional)</label><input type="text" name="reason" maxlength="400">'
        '<button type="submit">Timeout setzen</button></form>'
        f'<form method="post">{base}<input type="hidden" name="action" value="kick">'
        '<label>Mitglieder-ID für Kick</label><input type="text" name="target_id" inputmode="numeric" required>'
        '<label>Grund (optional)</label><input type="text" name="reason" maxlength="400">'
        '<label>Zur Bestätigung KICK eingeben</label><input type="text" name="confirm" required>'
        '<button type="submit" class="secondary">Mitglied kicken</button></form>'
        f'<form method="post">{base}<input type="hidden" name="action" value="ban">'
        '<label>Mitglieder-ID für Ban</label><input type="text" name="target_id" inputmode="numeric" required>'
        '<label>Grund (optional)</label><input type="text" name="reason" maxlength="400">'
        '<label>Zur Bestätigung BAN eingeben</label><input type="text" name="confirm" required>'
        '<button type="submit" class="secondary">Mitglied bannen</button></form></section>'
    )
    cleanup = (
        '<section class="card"><h2>🧹 Nachrichten löschen</h2><p>Unwiderruflich; es können 1–100 aktuelle Nachrichten entfernt werden.</p>'
        f'<form method="post">{base}<input type="hidden" name="action" value="purge">'
        f'<label>Kanal</label><select name="channel_id" required>{channel_options}</select>'
        '<label>Anzahl (1–100)</label><input type="text" name="amount" value="10" inputmode="numeric" required>'
        '<label>Grund (optional)</label><input type="text" name="reason" maxlength="400">'
        '<label>Zur Bestätigung LOESCHEN eingeben</label><input type="text" name="confirm" required>'
        '<button type="submit" class="secondary">Nachrichten löschen</button></form></section>'
    )
    body = (
        f'<h1>⚡ Aktionszentrale · {html.escape(guild.name)}</h1>'
        '<p class="muted">Direkte Discord-Aktionen. Berechtigungen werden beim Absenden erneut geprüft.</p>'
        + result_html + '<div class="grid"><div>' + announcement + cleanup + '</div><div>' + moderation + '</div></div>'
        + f'<p><a class="button secondary" href="/guild/{gid}">← Zur Serververwaltung</a></p>'
    )
    return _render(guild.name + " · Aktionszentrale", body)


@app.route("/create-module", methods=["POST"])
def create_module():

    login = _require_login()
    if login:
        return login
    if not _csrf_ok():
        abort(400, "CSRF-Prüfung fehlgeschlagen.")
    guild, response = _authorized_guild(request.form.get("guild_id", ""))
    if response:
        return response
    name = request.form.get("module_name", "").strip()
    description = request.form.get("description", "").strip()
    command = request.form.get("command_name", "").strip()
    import re
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,39}", name):
        abort(400, "Der Module name darf nur Buchstaben, Zahlen und Unterstriche enthalten und muss mit einem Buchstaben beginnen.")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", command):
        abort(400, "Der Befehlsname muss klein geschrieben sein und darf Buchstaben, Zahlen und Bindestriche enthalten.")
    description = description[:120].replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    code = f'''"""IronWolf-Modul: {description or name}

Erstellt über das IronWolf Control Center. Prüfe und passe die Datei an,
bevor du sie als Extension lädst.
"""
import discord
from discord import app_commands
from discord.ext import commands


class {name}(commands.Cog):
    """{description or name}"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="{command}", description="{(description or name).replace(chr(34), chr(39))[:100]}")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def example(self, interaction: discord.Interaction):
        """Beispiel-Slash-Befehl für dein neues Modul."""
        await interaction.response.send_message(
            "Dein neues IronWolf-Modul funktioniert. Passe diese Antwort an!",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog({name}(bot))
'''
    filename = MODULE_OUTPUT_DIR / f"{name}.py"
    filename.write_text(code, encoding="utf-8")
    modules = _system_modules_read()
    module_id = secrets.token_urlsafe(12)
    modules[module_id] = {
        "id": module_id,
        "name": name,
        "command": command,
        "title": name.replace("_", " "),
        "description": description or f"Neues IronWolf-Modul: {name}",
        "guild_id": str(guild.id),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "draft",
        "code": code,
    }
    _system_modules_write(modules)
    response = make_response(code)
    response.headers["Content-Type"] = "text/x-python; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{name}.py"'
    return response


def start_dashboard(bot, config, save_json, guild_config):
    """Start the Flask dashboard once in a background thread."""
    global _bot, _config, _save_json, _guild_config
    if getattr(bot, "_dashboard_started", False):
        return
    _bot, _config, _save_json, _guild_config = bot, config, save_json, guild_config
    bot.add_listener(_teamlist_refresh_on_ready, "on_ready")
    # start_dashboard can be initialized after the bot's first on_ready event;
    # in that case the listener above will not run until a later reconnect.
    # Start the background synchronizer immediately when the gateway is already ready.
    try:
        if bot.is_ready() and getattr(bot, "loop", None) and bot.loop.is_running():
            bot.loop.call_soon_threadsafe(
                lambda: asyncio.create_task(_ensure_teamlist_refresh_task())
            )
    except Exception as exc:
        print(f"[DASHBOARD] Teamlist background task could not be scheduled at startup: {type(exc).__name__}: {exc}", flush=True)
    try:
        import voice_support_dashboard
        voice_support_dashboard.register()
    except Exception as exc:
        print(f"[DASHBOARD] Voice support settings route could not be registered: {type(exc).__name__}: {exc}", flush=True)
    app.secret_key = _env("DASHBOARD_SECRET_KEY") or app.secret_key
    try:
        import image_generation
        app.view_functions["dashboard_render"] = _render
        image_generation.register(app, _authorized_guild, _csrf_ok, _csrf_field)
        print("[DASHBOARD] AI image generator routes registered.", flush=True)
    except Exception as exc:
        print(f"[DASHBOARD] AI image generator route registration failed: {type(exc).__name__}: {exc}", flush=True)
    if not _env("DASHBOARD_SECRET_KEY"):
        print("[DASHBOARD] WARNING: DASHBOARD_SECRET_KEY is not set; sessions will reset on restart.", flush=True)
    port = int(os.getenv("PORT", "8080"))
    def run_dashboard():
        try:
            from waitress import serve
            serve(app, host="0.0.0.0", port=port, threads=8)
        except Exception as exc:
            print(f"[DASHBOARD] Production server failed: {type(exc).__name__}: {exc}", flush=True)

    thread = threading.Thread(
        target=run_dashboard,
        name="ironwolf-dashboard",
        daemon=True,
    )
    thread.start()
    bot._dashboard_started = True
    print(f"[DASHBOARD] Listening on 0.0.0.0:{port}", flush=True)


@app.route("/guild/<guild_id>/wolfpulse", methods=["GET"])
def guild_wolfpulse(guild_id):
    """Read-only server readiness report for the IronWolf Control Center."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    me = guild.me
    checks = [
        ("Welcome channel", cfg.get("welcome_channel"), "welcome_channel"),
        ("Verifizierungskanal", cfg.get("verify_channel"), "verify_channel"),
        ("Moderations-Logkanal", cfg.get("log_channel_id"), "log_channel_id"),
        ("Security log channel", cfg.get("security_log_channel"), "security_log_channel"),
    ]
    rows = []
    ready = 0
    for label, raw_id, key in checks:
        channel = guild.get_channel(int(raw_id)) if str(raw_id or "").isdigit() else None
        if channel is not None:
            ready += 1
            status = '<span class="pill">Konfiguriert</span>'
            detail = html.escape(getattr(channel, "mention", channel.name))
        else:
            status = '<span class="pill">Offen</span>'
            detail = "Noch nicht eingerichtet"
        rows.append(
            '<div class="card" style="margin:12px 0"><strong>' + html.escape(label) +
            '</strong><div class="muted" style="margin-top:8px">' + detail +
            '</div><div style="margin-top:10px">' + status + '</div></div>'
        )
    permissions = {
        "Nachrichten senden": bool(me and me.guild_permissions.send_messages),
        "Nachrichtenverlauf lesen": bool(me and me.guild_permissions.read_message_history),
        "Kanäle verwalten": bool(me and me.guild_permissions.manage_channels),
        "Rollen verwalten": bool(me and me.guild_permissions.manage_roles),
        "Mitglieder moderieren": bool(me and me.guild_permissions.moderate_members),
    }
    permission_rows = []
    for label, enabled in permissions.items():
        pill = '<span class="pill">' + ("OK" if enabled else "Prüfen") + '</span>'
        permission_rows.append('<div class="card" style="margin:12px 0"><strong>' +
            html.escape(label) + '</strong><div style="margin-top:10px">' + pill + '</div></div>')
    missing = len(checks) - ready
    body = (
        '<section class="card"><h1>🐺 WolfPulse · Server-Check</h1>'
        '<p class="muted">Live-Prüfung der wichtigsten IronWolf-Einstellungen und Bot-Rechte. '
        'Diese Seite verändert keine Serverkonfiguration.</p>'
        '<div class="grid">'
        '<div class="card"><div class="muted">Mitglieder</div><h2>' + str(guild.member_count or len(guild.members)) + '</h2></div>'
        '<div class="card"><div class="muted">Text- und Voice-Kanäle</div><h2>' + str(len(guild.channels)) + '</h2></div>'
        '<div class="card"><div class="muted">Rollen</div><h2>' + str(len(guild.roles)) + '</h2></div>'
        '<div class="card"><div class="muted">Konfigurationschecks</div><h2>' + str(ready) + '/' + str(len(checks)) + '</h2></div>'
        '</div></section><section class="card"><h2>Konfiguration</h2>' + ''.join(rows) +
        '</section><section class="card"><h2>Bot-Berechtigungen</h2>' + ''.join(permission_rows) +
        '</section><section class="card"><h2>Empfohlene nächste Schritte</h2><p>' +
        (str(missing) + ' der vier geprüften Kanäle fehlen oder zeigen auf einen nicht verfügbaren Kanal. '
         'Richte sie im Control Center ein und prüfe anschließend erneut.' if missing else
         'Alle vier geprüften Kanäle sind eingerichtet. Prüfe zusätzlich die Rechte im jeweiligen Kanal.') +
        '</p><p><a href="/guild/' + str(guild.id) + '">All server settings ↗</a></p></section>'
    )
    return _page("WolfPulse", body)


@app.route("/guild/<guild_id>/wolfanalytics")
def guild_wolfanalytics(guild_id):
    """Private, server-scoped activity analytics page."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)
    if not guild_has_feature(cfg, "wolfanalytics"):
        body = (
            '<section class="card"><h1>📊 WolfAnalytics · Premium</h1>'
            '<p>WolfAnalytics ist eine Premium-Funktion – genau wie das Schicht- und Zeiterfassungssystem.</p>'
            '<p>Aktiviere Premium für diesen Server, um Statistiken, Diagramme und Discord-Berichte freizuschalten.</p>'
            '<a class="button" href="/guild/' + str(guild.id) + '/premium">✨ Premium verwalten</a></section>'
        )
        return _page("WolfAnalytics · Premium erforderlich", body)
    period = request.args.get("period", "24h")
    if period not in {"24h", "7day", "30day"}:
        abort(400, "Ungültiger Statistikzeitraum.")
    chart_type = request.args.get("chart", "column")
    if chart_type not in {"column", "bar", "line"}:
        abort(400, "Ungültiger Diagrammtyp.")
    stats = wolfanalytics_get_stats(guild.id, period)
    labels = {"24h": "Letzte 24 Stunden", "7day": "Letzte 7 Tage", "30day": "Letzte 30 Tage"}
    items = [("Joins", stats["joins"], "#55c2a3"), ("Leaves", stats["leaves"], "#f08a79"), ("Nachrichten", stats["messages"], "#78a9f5")]
    maximum = max((value for _, value, _ in items), default=0) or 1
    if chart_type == "line":
        timeline = wolfanalytics_get_timeline(guild.id, period)
        chart_html = '<div style="height:300px;padding:20px 8px"><svg viewBox="0 0 900 260" role="img" aria-label="Aktivitätsverlauf" style="width:100%;height:100%;overflow:visible">'
        colors = {"joins": "#55c2a3", "leaves": "#f08a79", "messages": "#78a9f5"}
        maximum = max((bucket[key] for bucket in timeline for key in colors), default=0) or 1
        for key, color in colors.items():
            points = []
            for index, bucket in enumerate(timeline):
                x = 20 + index / max(1, len(timeline) - 1) * 860
                y = 235 - bucket[key] / maximum * 210
                points.append(f"{x:.1f},{y:.1f}")
            chart_html += '<polyline fill="none" stroke="' + color + '" stroke-width="4" stroke-linecap="round" stroke-linejoin="round" points="' + ' '.join(points) + '"/>'
        chart_html += '</svg><div style="display:flex;gap:24px;flex-wrap:wrap"><span>🟢 Joins</span><span>🔴 Leaves</span><span>🔵 Nachrichten</span></div></div>'
    elif chart_type == "column":
        chart_html = '<div style="height:300px;display:flex;align-items:end;justify-content:space-around;gap:18px;padding:25px 12px 0;border-bottom:1px solid var(--border,#334155)">'
        for label, value, color in items:
            bar_height = max(4, int(value / maximum * 220))
            chart_html += '<div style="flex:1;display:flex;flex-direction:column;align-items:center;justify-content:end;height:100%;gap:9px"><strong>' + format(value, ",") + '</strong><div style="width:min(100%,110px);height:' + str(bar_height) + 'px;background:' + color + ';border-radius:12px 12px 3px 3px"></div><span>' + label + '</span></div>'
        chart_html += '</div>'
    else:
        chart_html = '<div style="display:grid;gap:24px;padding:20px 0">'
        for label, value, color in items:
            chart_html += '<div><div style="display:flex;justify-content:space-between;margin-bottom:8px"><strong>' + label + '</strong><strong>' + format(value, ",") + '</strong></div><div style="height:25px;background:var(--surface-2,#263244);border-radius:8px;overflow:hidden"><div style="height:100%;width:' + str(max(1, value / maximum * 100)) + '%;background:' + color + ';border-radius:8px"></div></div></div>'
        chart_html += '</div>'
    period_links = ''.join('<a class="button secondary" href="/guild/' + str(guild.id) + '/wolfanalytics?period=' + key + '&chart=' + chart_type + '">' + label + '</a>' for key, label in [("24h", "24 Stunden"), ("7day", "7 Tage"), ("30day", "30 Tage")])
    chart_links = ''.join('<a class="button secondary" href="/guild/' + str(guild.id) + '/wolfanalytics?period=' + period + '&chart=' + key + '">' + label + '</a>' for key, label in [("column", "Säulendiagramm"), ("bar", "Balkendiagramm"), ("line", "📈 Liniendiagramm")])
    cfg = _guild_config(guild.id)
    configured_channel = cfg.get("analytics_log_channel")
    channel = guild.get_channel(int(configured_channel)) if str(configured_channel or "").isdigit() else None
    channel_text = channel.mention if channel else "Noch kein Berichtskanal ausgewählt"
    body = (
        '<section class="card"><h1>📊 WolfAnalytics</h1><p class="muted">Serveraktivität im Überblick: Beitritte, Austritte und Nachrichten. Es werden nur Zähler und Zeitstempel gespeichert – keine Nachrichteninhalte.</p>'
        '<div style="display:flex;gap:10px;flex-wrap:wrap;margin:18px 0">' + period_links + '</div>'
        '<div style="display:flex;gap:10px;flex-wrap:wrap;margin:12px 0">' + chart_links + '</div>'
        '<h2>' + labels[period] + '</h2><div class="card">' + chart_html + '</div>'
        '<div class="grid"><div class="card"><strong>👋 Joins</strong><h2>' + format(stats["joins"], ",") + '</h2></div>'
        '<div class="card"><strong>🚪 Leaves</strong><h2>' + format(stats["leaves"], ",") + '</h2></div>'
        '<div class="card"><strong>💬 Nachrichten</strong><h2>' + format(stats["messages"], ",") + '</h2></div></div>'
        '<p class="muted">Hinweis: Die Erfassung beginnt mit dem Aktivieren von WolfAnalytics. Frühere Aktivitäten werden nicht rückwirkend gezählt.</p></section>'
        '<section class="card"><h2>Discord-Berichte</h2><p>Aktueller Berichtskanal: ' + channel_text + '</p>'
        '<p>Wähle den Berichtskanal unter <a href="/guild/' + str(guild.id) + '?section=channels">Servereinstellungen → Kanäle</a>. Der Bot kann dort einen Statistikbericht als Bild posten.</p></section>'
    )
    return _page("WolfAnalytics · Statistiken", body)


@app.route("/guild/<guild_id>/wolfchronicle", methods=["GET", "POST"])
def guild_wolfchronicle(guild_id):
    """Shared, OAuth-protected incident timeline for the bot and website."""
    guild, response = _authorized_guild(guild_id)
    if response:
        return response
    cfg = _guild_config(guild.id)

    if request.method == "POST":
        if not _csrf_ok():
            abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
        action = request.form.get("action", "")
        if action == "create":
            try:
                incident = create_incident(
                    cfg,
                    incident_type=request.form.get("incident_type", "other"),
                    severity=request.form.get("severity", "medium"),
                    title=request.form.get("title", ""),
                    summary=request.form.get("summary", ""),
                    reporter_id=session.get("user_id", "dashboard"),
                    source="dashboard",
                )
            except ValueError as exc:
                abort(400, str(exc))
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "wolfchronicle.create", session.get("user_id"), f"Vorfall {incident['id']} erstellt")
        elif action == "update":
            incident_id = request.form.get("incident_id", "")
            status = request.form.get("status", "")
            note = request.form.get("resolution_note", "")
            try:
                updated = update_incident(cfg, incident_id, status=status, resolution_note=note)
            except ValueError as exc:
                abort(400, str(exc))
            if updated is None:
                abort(404, "Dieser Vorfall wurde nicht gefunden.")
            _save_json(data_path("config.json"), _config)
            _audit_dashboard_change(guild.id, "wolfchronicle.update", session.get("user_id"), f"Vorfall {updated['id']} → {updated['status_label']}")
        else:
            abort(400, "Unbekannte Aktion.")
        return redirect(url_for("guild_wolfchronicle", guild_id=guild.id))

    incidents = list_incidents(cfg, limit=50)
    type_options = "".join(
        '<option value="' + key + '">' + html.escape(label) + '</option>'
        for key, label in INCIDENT_TYPES.items()
    )
    severity_options = "".join(
        '<option value="' + key + '"' + (' selected' if key == "medium" else '') + '>' +
        html.escape(label) + '</option>'
        for key, label in SEVERITIES.items()
    )
    status_options = "".join(
        '<option value="' + key + '">' + html.escape(label) + '</option>'
        for key, label in STATUSES.items()
    )
    cards = []
    for item in incidents:
        created = html.escape(str(item.get("created_at", "Unbekannt"))[:19].replace("T", " "))
        status = item.get("status", "open")
        item_status_options = status_options.replace(
            '<option value="' + status + '">',
            '<option value="' + status + '" selected>',
        )
        status_label = html.escape(str(item.get("status_label", STATUSES.get(status, status))))
        resolution_note = html.escape(str(item.get("resolution_note", "")))
        card = (
            '<section class="card"><div class="pill">' + html.escape(str(item.get("severity_label", "Mittel"))) +
            ' · ' + status_label + '</div><h2>' + html.escape(str(item.get("title", "Vorfall"))) + '</h2>'
            '<p class="muted">' + html.escape(str(item.get("type_label", "Sonstiger Vorfall"))) +
            ' · ID <code>' + html.escape(str(item.get("id", ""))) + '</code> · ' + created + ' UTC</p>'
            '<p>' + html.escape(str(item.get("summary", ""))) + '</p>'
        )
        if status != "resolved":
            card += (
                '<form method="post">' + _csrf_field() +
                '<input type="hidden" name="action" value="update">'
                '<input type="hidden" name="incident_id" value="' + html.escape(str(item.get("id", "")), quote=True) + '">'
                '<label>Status<select name="status">' + item_status_options + '</select></label>'
                '<label>Abschlussnotiz (optional, wird nur bei „Abgeschlossen“ gespeichert)'
                '<input type="text" name="resolution_note" maxlength="500" placeholder="z. B. Ursache behoben, Schutz geprüft"></label>'
                '<button type="submit">Status aktualisieren</button></form>'
            )
        elif resolution_note:
            card += '<p class="notice"><strong>Abschlussnotiz:</strong> ' + resolution_note + '</p>'