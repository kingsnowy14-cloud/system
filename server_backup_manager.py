"""Admin-only server backup snapshots and safe structure restoration."""
import asyncio
import base64
import json
import io
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from storage import data_path

ROOT = data_path("server_backups")
ROOT.mkdir(parents=True, exist_ok=True)
INDEX = ROOT / "index.json"
PENDING = data_path("server_backup_pending_roles.json")
_LOCK = threading.RLock()


def _read(path, fallback):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value
    except (OSError, json.JSONDecodeError):
        return fallback


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def list_backups(guild_id=None):
    with _LOCK:
        index = _read(INDEX, {})
        records = [dict(v, code=k) for k, v in index.items() if isinstance(v, dict)]
        if guild_id is not None:
            records = [item for item in records if str(item.get("source_guild_id")) == str(guild_id)]
        return sorted(records, key=lambda item: item.get("created_at", ""), reverse=True)


def get_backup(code):
    code = str(code or "").strip().upper()
    with _LOCK:
        item = _read(INDEX, {}).get(code)
        if not isinstance(item, dict):
            raise ValueError("Backup-Code nicht gefunden.")
        if item.get("used_at"):
            raise ValueError("Dieser Backup-Code wurde bereits eingelöst und ist abgelaufen.")
        path = ROOT / (code + ".json")
        snapshot = _read(path, None)
        if not isinstance(snapshot, dict):
            raise ValueError("Die Backup-Datei fehlt oder ist beschädigt.")
        return item, snapshot


def delete_backup(code, guild_id=None):
    code = str(code or "").strip().upper()
    with _LOCK:
        index = _read(INDEX, {})
        item = index.get(code)
        if not isinstance(item, dict) or (guild_id is not None and str(item.get("source_guild_id")) != str(guild_id)):
            return False
        index.pop(code, None)
        (ROOT / (code + ".json")).unlink(missing_ok=True)
        _write(INDEX, index)
        return True



def mark_backup_used(code, target_guild_id=None, target_guild_name=None):
    """Mark a code as redeemed after a successful restore."""
    code = str(code or "").strip().upper()
    with _LOCK:
        index = _read(INDEX, {})
        item = index.get(code)
        if not isinstance(item, dict) or item.get("used_at"):
            return False
        item["used_at"] = datetime.now(timezone.utc).isoformat()
        item["used_in_guild_id"] = str(target_guild_id) if target_guild_id else None
        item["used_in_guild_name"] = str(target_guild_name) if target_guild_name else None
        _write(INDEX, index)
        return True


async def apply_existing_server_attribution(bot):
    """Add IronWolf attribution to servers that redeemed a backup before this feature."""
    attribution = " • Powered by IronWolf"
    updated = 0
    failed = 0
    for record in list_backups():
        target_id = record.get("used_in_guild_id")
        if not record.get("used_at") or not str(target_id or "").isdigit():
            continue
        guild = bot.get_guild(int(target_id))
        if guild is None:
            continue
        current = str(getattr(guild, "description", None) or "").strip()
        if "Powered by IronWolf" in current:
            continue
        try:
            description = current[:max(0, 120 - len(attribution))] + attribution
            await guild.edit(description=description, reason="IronWolf attribution for previously restored server backup")
            updated += 1
        except (discord.Forbidden, discord.HTTPException, AttributeError) as exc:
            failed += 1
            print(f"[SERVER BACKUP] Could not add attribution to guild {guild.id}: {type(exc).__name__}", flush=True)
    print(f"[SERVER BACKUP] Existing restored-server attribution: updated={updated}, failed={failed}", flush=True)
    return {"updated": updated, "failed": failed}


def _overwrite_dump(channel):
    rows = []
    for target, overwrite in channel.overwrites.items():
        kind = "role" if isinstance(target, discord.Role) else "member"
        allow, deny = overwrite.pair()
        rows.append({"kind": kind, "id": str(target.id), "allow": allow.value, "deny": deny.value})
    return rows


async def capture_guild(guild, config):
    roles = []
    for role in sorted(guild.roles, key=lambda x: x.position):
        roles.append({
            "id": str(role.id), "name": role.name, "permissions": role.permissions.value,
            "color": role.color.value, "hoist": role.hoist, "mentionable": role.mentionable,
            "position": role.position, "managed": role.managed, "default": role.is_default(),
        })
    channels = []
    for channel in sorted(guild.channels, key=lambda x: (getattr(x, "position", 0), x.id)):
        kind = "category" if isinstance(channel, discord.CategoryChannel) else (
            "forum" if isinstance(channel, discord.ForumChannel) else
            "stage" if isinstance(channel, discord.StageChannel) else
            "voice" if isinstance(channel, discord.VoiceChannel) else
            "text" if isinstance(channel, discord.TextChannel) else None
        )
        if not kind:
            continue
        row = {
            "id": str(channel.id), "name": channel.name, "kind": kind,
            "position": channel.position, "category_id": str(channel.category_id) if channel.category_id else None,
            "overwrites": _overwrite_dump(channel),
        }
        if kind in {"text", "forum"}:
            row.update({"topic": channel.topic, "nsfw": channel.nsfw, "slowmode": channel.slowmode_delay})
        if kind == "forum":
            row.update({"default_auto_archive_duration": channel.default_auto_archive_duration, "default_thread_slowmode_delay": channel.default_thread_slowmode_delay})
        if kind in {"voice", "stage"}:
            row.update({"bitrate": channel.bitrate, "user_limit": channel.user_limit})
        channels.append(row)

    members, bots = [], []
    for member in list(guild.members):
        record = {"id": str(member.id), "name": str(member), "display_name": member.display_name,
                  "joined_at": member.joined_at.isoformat() if member.joined_at else None,
                  "account_created_at": member.created_at.isoformat() if member.created_at else None,
                  "role_ids": [str(r.id) for r in member.roles if not r.is_default() and not r.managed]}
        (bots if member.bot else members).append(record)

    settings = {
        "name": guild.name,
        "description": getattr(guild, "description", None),
        "verification_level": guild.verification_level.value,
        "default_notifications": guild.default_notifications.value,
        "explicit_content_filter": guild.explicit_content_filter.value,
        "afk_timeout": guild.afk_timeout,
        "system_channel_id": str(guild.system_channel.id) if guild.system_channel else None,
        "rules_channel_id": str(guild.rules_channel.id) if getattr(guild, "rules_channel", None) else None,
        "public_updates_channel_id": str(guild.public_updates_channel.id) if getattr(guild, "public_updates_channel", None) else None,
        "afk_channel_id": str(guild.afk_channel.id) if guild.afk_channel else None,
    }
    assets = {"emojis": [], "stickers": []}
    for emoji in guild.emojis:
        try:
            assets["emojis"].append({"name": emoji.name, "animated": emoji.animated, "image": base64.b64encode(await emoji.read()).decode("ascii")})
        except (discord.HTTPException, discord.Forbidden):
            continue
    for sticker in guild.stickers:
        try:
            assets["stickers"].append({"name": sticker.name, "description": sticker.description, "tags": sticker.emoji, "format": sticker.format.value, "image": base64.b64encode(await sticker.read()).decode("ascii")})
        except (discord.HTTPException, discord.Forbidden):
            continue
    automod = []
    try:
        for rule in await guild.fetch_auto_moderation_rules():
            automod.append({"name": rule.name, "event_type": rule.event_type.value, "trigger_type": rule.trigger.type.value, "keyword_filter": list(getattr(rule.trigger, "keyword_filter", []) or []), "regex_patterns": list(getattr(rule.trigger, "regex_patterns", []) or []), "allow_list": list(getattr(rule.trigger, "allow_list", []) or []), "enabled": rule.enabled})
    except (AttributeError, discord.Forbidden, discord.HTTPException):
        pass

    bot_messages = []
    me = guild.me
    if me:
        for channel in guild.text_channels[:100]:
            if not channel.permissions_for(me).read_message_history:
                continue
            try:
                channel_bot_messages = []
                async for message in channel.history(limit=None, oldest_first=False):
                    if message.author.id == me.id and (message.content or message.embeds):
                        channel_bot_messages.append(message)
                        if len(channel_bot_messages) >= 5:
                            break
                for message in reversed(channel_bot_messages):
                    bot_messages.append({
                        "channel_id": str(channel.id), "content": message.content[:1900],
                        "embeds": [e.to_dict() for e in message.embeds[:5]],
                    })
            except (discord.Forbidden, discord.HTTPException):
                continue

    return {
        "schema": 2, "source_guild_id": str(guild.id), "source_guild_name": guild.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "settings": settings, "assets": assets, "automod": automod,
        "roles": roles, "channels": channels, "members": members, "bots": bots,
        "bot_messages": bot_messages, "config": config if isinstance(config, dict) else {},
    }


async def create_backup(guild, config, limit=5, automatic=False):
    snapshot = await capture_guild(guild, config)
    with _LOCK:
        index = _read(INDEX, {})
        own = [(k, v) for k, v in index.items() if str(v.get("source_guild_id")) == str(guild.id)]
        if len(own) >= limit:
            if automatic:
                oldest = sorted(own, key=lambda pair: pair[1].get("created_at", ""))
                if not oldest:
                    return None
                old_code = oldest[0][0]
                (ROOT / (old_code + ".json")).unlink(missing_ok=True)
                index.pop(old_code, None)
            else:
                raise ValueError(f"Maximal {limit} Backups für diesen Server. Lösche zuerst einen alten Backup-Code.")
        code = secrets.token_hex(4).upper()
        while code in index:
            code = secrets.token_hex(4).upper()
        path = ROOT / (code + ".json")
        _write(path, snapshot)
        index[code] = {
            "source_guild_id": str(guild.id), "source_guild_name": guild.name,
            "created_at": snapshot["created_at"], "automatic": bool(automatic),
            "member_count": len(snapshot["members"]), "bot_count": len(snapshot["bots"]),
            "role_count": len(snapshot["roles"]), "channel_count": len(snapshot["channels"]),
        }
        _write(INDEX, index)
    return code


def _remap(value, mapping):
    if isinstance(value, dict):
        return {mapping.get(str(k), k): _remap(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_remap(v, mapping) for v in value]
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, int):
        return int(mapping.get(str(value), value))
    return value


async def _suspects_from_audit(guild, bot_user_id, backup_created_at=None, excluded_user_ids=None):
    scores = {}
    actions = {}
    excluded_user_ids = {int(uid) for uid in (excluded_user_ids or []) if str(uid).isdigit()}
    try:
        cutoff = None
        if backup_created_at:
            try:
                cutoff = datetime.fromisoformat(str(backup_created_at).replace("Z", "+00:00"))
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                cutoff = None
        async for entry in guild.audit_logs(limit=150):
            if cutoff and getattr(entry, "created_at", None) and entry.created_at < cutoff:
                continue
            actor = getattr(entry, "user", None)
            if actor is None or actor.bot or actor.id == bot_user_id or actor.id in excluded_user_ids:
                continue
            action = str(getattr(entry, "action", ""))
            destructive = ("channel_delete", "role_delete", "member_ban_add", "member_kick",
                           "webhook_delete", "integration_delete", "emoji_delete", "sticker_delete",
                           "member_prune", "guild_update")
            if not any(token in action for token in destructive):
                continue
            scores[actor.id] = scores.get(actor.id, 0) + 5
            actions.setdefault(actor.id, set()).add(action)
    except (discord.Forbidden, discord.HTTPException):
        pass
    # Also flag very new accounts that joined after the snapshot (a useful raid signal).
    if cutoff:
        now = datetime.now(timezone.utc)
        for member in list(guild.members):
            if member.bot or not member.joined_at or member.joined_at < cutoff:
                continue
            created = member.created_at
            if created and (now - created).total_seconds() <= 30 * 86400:
                scores[member.id] = scores.get(member.id, 0) + 3
                actions.setdefault(member.id, set()).add("recent_account_join")
    ranked = sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))
    return [(uid, score, sorted(actions.get(uid, set()))) for uid, score in ranked[:3] if score > 0]


async def restore_backup(bot, guild, code, global_config, save_config, invoking_user_id=None):
    meta, snap = get_backup(code)
    if snap.get("schema") not in {1, 2}:
        raise ValueError("Diese Backup-Version wird nicht unterstützt.")
    suspects = await _suspects_from_audit(guild, bot.user.id if bot.user else 0, snap.get("created_at"), excluded_user_ids=[invoking_user_id] if invoking_user_id else [])
    suspect_ids = {str(uid) for uid, _score, _actions in suspects}
    role_map, channel_map = {str(snap.get("source_guild_id")): str(guild.default_role.id)}, {}

    # Full replacement: remove existing channels and all deletable, non-managed roles.
    deleted_channels = 0
    failed_channel_deletes = 0
    deleted_roles = 0
    failed_role_deletes = 0
    for existing_channel in list(guild.channels):
        try:
            await existing_channel.delete(reason=f"IronWolf full server replacement {code}")
            deleted_channels += 1
        except (discord.Forbidden, discord.HTTPException):
            failed_channel_deletes += 1
    for existing_role in sorted(guild.roles, key=lambda x: x.position, reverse=True):
        # @everyone and integration/bot-managed roles cannot be deleted through Discord.
        if existing_role.is_default() or existing_role.managed:
            continue
        try:
            await existing_role.delete(reason=f"IronWolf full server replacement {code}")
            deleted_roles += 1
        except (discord.Forbidden, discord.HTTPException):
            failed_role_deletes += 1

    settings = snap.get("settings", {})
    try:
        edit_args = {
            "name": str(settings.get("name") or snap.get("source_guild_name") or guild.name)[:100],
            "verification_level": discord.VerificationLevel(int(settings.get("verification_level", 0))),
            "default_notifications": discord.NotificationLevel(int(settings.get("default_notifications", 0))),
            "explicit_content_filter": discord.ContentFilter(int(settings.get("explicit_content_filter", 0))),
            "afk_timeout": int(settings.get("afk_timeout", 300)),
        }
        # Mark servers restored from a backup with IronWolf attribution.
        attribution = " • Powered by IronWolf"
        original_description = str(settings.get("description") or "").strip()
        edit_args["description"] = (original_description[:max(0, 120 - len(attribution))] + attribution)
        await guild.edit(reason=f"IronWolf server backup {code}", **edit_args)
    except (AttributeError, TypeError, ValueError, discord.Forbidden, discord.HTTPException):
        pass

    # Recreate ordinary roles first; managed and @everyone roles are controlled by Discord.
    for row in sorted(snap.get("roles", []), key=lambda x: x.get("position", 0)):
        if row.get("default") or row.get("managed"):
            continue
        try:
            role = await guild.create_role(
                name=str(row.get("name", "Restored role"))[:100],
                permissions=discord.Permissions(int(row.get("permissions", 0))),
                colour=discord.Colour(int(row.get("color", 0))),
                hoist=bool(row.get("hoist")), mentionable=bool(row.get("mentionable")),
                reason=f"IronWolf server backup {code}",
            )
            role_map[str(row["id"])] = str(role.id)
        except (discord.Forbidden, discord.HTTPException):
            continue

    def make_overwrites(rows):
        result = {}
        for row in rows:
            target = None
            if row.get("kind") == "role":
                rid = role_map.get(str(row.get("id")))
                target = guild.get_role(int(rid)) if rid else None
            else:
                member = guild.get_member(int(row.get("id", 0))) if str(row.get("id", "")).isdigit() else None
                target = member
            if target is None:
                continue
            allow = discord.Permissions(int(row.get("allow", 0)))
            deny = discord.Permissions(int(row.get("deny", 0)))
            result[target] = discord.PermissionOverwrite.from_pair(allow, deny)
        return result

    # Categories before their child channels.
    rows = sorted(snap.get("channels", []), key=lambda x: (0 if x.get("kind") == "category" else 1, x.get("position", 0)))
    for row in rows:
        try:
            overwrites = make_overwrites(row.get("overwrites", []))
            if row.get("kind") == "category":
                channel = await guild.create_category(str(row.get("name", "Restored category"))[:100], overwrites=overwrites, reason=f"IronWolf backup {code}")
            else:
                category_id = channel_map.get(str(row.get("category_id")))
                category = guild.get_channel(int(category_id)) if category_id else None
                if row.get("kind") == "text":
                    channel = await guild.create_text_channel(
                        str(row.get("name", "restored-channel"))[:100], category=category, overwrites=overwrites,
                        topic=(row.get("topic") or None), nsfw=bool(row.get("nsfw")),
                        slowmode_delay=min(21600, max(0, int(row.get("slowmode", 0) or 0))),
                        reason=f"IronWolf backup {code}",
                    )
                elif row.get("kind") == "forum":
                    channel = await guild.create_forum_channel(str(row.get("name", "restored-forum"))[:100], category=category, overwrites=overwrites, topic=row.get("topic") or None, nsfw=bool(row.get("nsfw")), slowmode_delay=min(21600, max(0, int(row.get("slowmode", 0) or 0))), default_auto_archive_duration=int(row.get("default_auto_archive_duration", 1440) or 1440), default_thread_slowmode_delay=min(21600, max(0, int(row.get("default_thread_slowmode_delay", 0) or 0))), reason=f"IronWolf backup {code}")
                elif row.get("kind") == "stage":
                    channel = await guild.create_stage_channel(str(row.get("name", "restored-stage"))[:100], category=category, overwrites=overwrites, bitrate=min(guild.bitrate_limit, max(8000, int(row.get("bitrate", 64000) or 64000))), user_limit=min(99, max(0, int(row.get("user_limit", 0) or 0))), reason=f"IronWolf backup {code}")
                else:
                    channel = await guild.create_voice_channel(
                        str(row.get("name", "restored-voice"))[:100], category=category, overwrites=overwrites,
                        bitrate=min(guild.bitrate_limit, max(8000, int(row.get("bitrate", 64000) or 64000))),
                        user_limit=min(99, max(0, int(row.get("user_limit", 0) or 0))),
                        reason=f"IronWolf backup {code}",
                    )
            channel_map[str(row["id"])] = str(channel.id)
        except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
            continue

    # Restore the complete saved hierarchy in one position update. This avoids
    # individual edits shifting neighbouring roles into the wrong order.
    restored_role_positions = {}
    ordered_role_rows = sorted(
        (row for row in snap.get("roles", []) if not row.get("default") and not row.get("managed")),
        key=lambda x: int(x.get("position", 0)),
    )
    for row in ordered_role_rows:
        new_id = role_map.get(str(row.get("id")))
        role = guild.get_role(int(new_id)) if new_id else None
        if role and not role.is_default() and not role.managed:
            restored_role_positions[role] = len(restored_role_positions) + 1
    if restored_role_positions:
        try:
            top_limit = max(1, guild.me.top_role.position - 1)
            # Keep every restored role below IronWolf's own highest role.
            normalized_positions = {
                role: min(position, top_limit)
                for role, position in restored_role_positions.items()
            }
            await guild.edit_role_positions(
                positions=normalized_positions,
                reason=f"IronWolf backup {code}: restore role hierarchy",
            )
        except (AttributeError, discord.Forbidden, discord.HTTPException, ValueError):
            pass

    # Recreate custom emojis and stickers where the bot has permission and capacity.
    assets = snap.get("assets", {})
    for row in assets.get("emojis", []):
        try:
            image = base64.b64decode(row.get("image", ""))
            await guild.create_custom_emoji(name=str(row.get("name", "restored"))[:32], image=image, reason=f"IronWolf backup {code}")
        except (discord.Forbidden, discord.HTTPException, ValueError):
            continue
    for row in assets.get("stickers", []):
        try:
            image = base64.b64decode(row.get("image", ""))
            await guild.create_sticker(name=str(row.get("name", "restored"))[:30], description=str(row.get("description") or "Restored sticker")[:100], tags=str(row.get("tags") or "wolf")[:30], file=discord.File(io.BytesIO(image), filename="restore.png"), reason=f"IronWolf backup {code}")
        except (AttributeError, discord.Forbidden, discord.HTTPException, ValueError):
            continue

    id_map = {**role_map, **channel_map}
    restored_settings = _remap(settings, id_map)
    try:
        ref_args = {}
        for key, arg in (("system_channel_id", "system_channel"), ("rules_channel_id", "rules_channel"), ("public_updates_channel_id", "public_updates_channel"), ("afk_channel_id", "afk_channel")):
            raw_id = restored_settings.get(key)
            if raw_id and str(raw_id).isdigit():
                ref_args[arg] = guild.get_channel(int(raw_id))
        await guild.edit(reason=f"IronWolf restore channel references {code}", **ref_args)
    except (AttributeError, TypeError, discord.Forbidden, discord.HTTPException):
        pass
    welcome = settings.get("welcome_screen")
    if welcome:
        try:
            welcome_channels = []
            for item in welcome.get("welcome_channels", []):
                new_channel = channel_map.get(str(item.get("channel_id")))
                channel_obj = guild.get_channel(int(new_channel)) if new_channel else None
                if channel_obj:
                    welcome_channels.append(discord.WelcomeScreenChannel(channel=channel_obj, description=str(item.get("description", ""))[:50], emoji_name=item.get("emoji_name")))
            await guild.edit_welcome_screen(enabled=bool(welcome.get("enabled")), welcome_channels=welcome_channels, description=welcome.get("description"), reason=f"IronWolf backup {code}")
        except (AttributeError, TypeError, discord.Forbidden, discord.HTTPException, ValueError):
            pass
    restored_config = _remap(snap.get("config", {}), id_map)
    if isinstance(restored_config, dict):
        global_config[str(guild.id)] = restored_config
        save_config(data_path("config.json"), global_config)

    # Existing members regain saved roles; future re-joins are handled by on_member_join.
    pending = _read(PENDING, {})
    target_pending = {}
    restored_members = 0
    for row in snap.get("members", []):
        uid = str(row.get("id", ""))
        if not uid.isdigit() or uid in suspect_ids:
            continue
        new_roles = [role_map[rid] for rid in row.get("role_ids", []) if rid in role_map]
        member = guild.get_member(int(uid))
        if member:
            assign = [guild.get_role(int(rid)) for rid in new_roles]
            assign = [r for r in assign if r and r < guild.me.top_role and r not in member.roles]
            if assign:
                try:
                    await member.add_roles(*assign, reason=f"IronWolf backup {code} member restoration")
                    restored_members += 1
                except (discord.Forbidden, discord.HTTPException):
                    pass
        elif new_roles:
            target_pending[uid] = new_roles
    pending[str(guild.id)] = target_pending
    _write(PENDING, pending)

    # Re-post saved bot-authored text and embeds where their channels were recreated.
    reposted = 0
    for row in snap.get("bot_messages", []):
        new_channel_id = channel_map.get(str(row.get("channel_id")))
        channel = guild.get_channel(int(new_channel_id)) if new_channel_id else None
        if not isinstance(channel, discord.TextChannel):
            continue
        try:
            embeds = [discord.Embed.from_dict(e) for e in row.get("embeds", [])[:5]]
            await channel.send(content=(row.get("content") or None), embeds=embeds)
            reposted += 1
        except (discord.Forbidden, discord.HTTPException, ValueError):
            continue

    invite_url = None
    invite_channel = next((guild.get_channel(int(cid)) for cid in channel_map.values()
                           if isinstance(guild.get_channel(int(cid)), discord.TextChannel)), None)
    if invite_channel and invite_channel.permissions_for(guild.me).create_instant_invite:
        try:
            invite_url = (await invite_channel.create_invite(max_age=0, max_uses=0, unique=True, reason=f"IronWolf backup {code} permanent member return")).url
        except (discord.Forbidden, discord.HTTPException):
            pass

    dm_sent = 0
    if invite_url:
        for row in snap.get("members", []):
            uid = str(row.get("id", ""))
            if not uid.isdigit() or uid in suspect_ids or guild.get_member(int(uid)):
                continue
            try:
                user = await bot.fetch_user(int(uid))
                server_name = str(snap.get("source_guild_name") or guild.name)
                bot_invite_url = (
                    f"https://discord.com/oauth2/authorize?client_id={bot.user.id}"
                    "&scope=bot%20applications.commands&permissions=0"
                ) if bot.user else "https://discord.com"
                message = (
                    f"🐺 **You’re invited back to {server_name}!**\n\n"
                    "We’ve brought the server back and would love to see you again. "
                    "Your community is ready for you — come reconnect with everyone!\n\n"
                    "✨ **Your saved roles** will be restored automatically where the server’s permissions allow.\n\n"
                    f"👉 **[CLICK HERE TO REJOIN]({invite_url})**\n"
                    "This is a permanent invite link, so you can use it whenever you’re ready.\n\n"
                    "Hope to see you soon! ❤️\n"
                    "— The server team\n\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    "**Powered by IronWolf**\n"
                    f"🤖 [Add IronWolf to your server]({bot_invite_url})\n"
                    "🌐 [IronWolf Website](https://ironwolf-bot.up.railway.app/)"
                )
                await user.send(message)
                dm_sent += 1
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                continue

    # Keep all restore reports and bot invitation links in one dedicated channel.
    log_channel = discord.utils.get(guild.text_channels, name="serverbackup-log")
    if log_channel is None and guild.me:
        try:
            log_overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True,
                    embed_links=True,
                ),
            }
            log_channel = await guild.create_text_channel(
                "serverbackup-log",
                topic="IronWolf server backup restoration reports, bot invitations and recovery details.",
                overwrites=log_overwrites,
                reason=f"IronWolf backup {code}: create dedicated backup log",
            )
        except (discord.Forbidden, discord.HTTPException):
            log_channel = None
    if log_channel is None:
        log_channel = next((guild.get_channel(int(cid)) for cid in channel_map.values()
                            if isinstance(guild.get_channel(int(cid)), discord.TextChannel)), None)
    if log_channel is None and guild.me:
        log_channel = next((channel for channel in guild.text_channels
                            if channel.permissions_for(guild.me).send_messages), None)
    if log_channel:
        embed = discord.Embed(title="🛡️ IronWolf · Server Backup Restored", description="The server structure and saved settings have been restored from the selected backup.", color=discord.Color.orange(), timestamp=datetime.now(timezone.utc))
        embed.add_field(name="Backup Code", value=f"`{code}`", inline=True)
        embed.add_field(name="Source Server ID", value=str(snap.get("source_guild_id")), inline=True)
        embed.add_field(name="Existing Channels Deleted", value=str(deleted_channels), inline=True)
        embed.add_field(name="Existing Roles Deleted", value=str(deleted_roles), inline=True)
        if failed_channel_deletes or failed_role_deletes:
            embed.add_field(
                name="⚠️ Items That Could Not Be Deleted",
                value=f"Channels: {failed_channel_deletes} • Roles: {failed_role_deletes}",
                inline=False,
            )
        embed.add_field(name="Members with Roles Restored", value=str(restored_members), inline=True)
        embed.add_field(name="Member Rejoin DMs Sent", value=str(dm_sent), inline=True)
        embed.add_field(name="Bot Messages Reposted", value=str(reposted), inline=True)
        bot_invite_links = 0
        bot_invite_failed = []
        invite_lines = []
        for row in snap.get("bots", []):
            uid = str(row.get("id", ""))
            if not uid.isdigit():
                continue
            label = str(row.get("name") or uid)[:70]
            invite_url = (f"https://discord.com/oauth2/authorize?client_id={uid}"
                          f"&scope=bot%20applications.commands&permissions=0"
                          f"&guild_id={guild.id}&disable_guild_select=true")
            invite_lines.append((uid, f"• **{label}** — [Invite bot]({invite_url})"))
        if invite_lines:
            for page_start in range(0, len(invite_lines), 8):
                page = invite_lines[page_start:page_start + 8]
                try:
                    await log_channel.send(
                        "**🤖 Bot invitation links** (each bot owner must approve the invite):\n"
                        + "\n".join(line for _uid, line in page)
                    )
                    bot_invite_links += len(page)
                except (discord.Forbidden, discord.HTTPException):
                    bot_invite_failed.extend(uid for uid, _line in page)

        unable_bot_ids = list(dict.fromkeys(bot_invite_failed))
        embed.add_field(
            name="🤖 Bot Invitations",
            value=(
                f"**Invitation links posted:** {bot_invite_links}\n"
                f"**Links that could not be posted:** {len(unable_bot_ids)}"
            ),
            inline=False,
        )
        if unable_bot_ids:
            embed.add_field(
                name="🚫 Bot Links Could Not Be Posted",
                value="\n".join(f"`{uid}`" for uid in unable_bot_ids[:30])[:1024],
                inline=False,
            )
        if suspects:
            lines = [f"• `{uid}` — Score {score} ({', '.join(actions)[:120]})" for uid, score, actions in suspects]
            embed.add_field(name="⚠️ Suspicious Accounts — No Roles or Rejoin DM", value="\n".join(lines)[:1024] + "\nReview with `/id USER_ID`.", inline=False)
        else:
            embed.add_field(name="Suspicious Accounts", value="No suspicious audit-log actors were detected. Check the bot’s View Audit Log permission if this seems incorrect.", inline=False)
        await log_channel.send(embed=embed)

    mark_backup_used(code, guild.id, guild.name)
    return {"roles": len(role_map), "channels": len(channel_map), "members": restored_members,
            "invites": dm_sent, "messages": reposted, "suspects": [x[0] for x in suspects]}


async def apply_pending_member_roles(member):
    pending = _read(PENDING, {})
    server = pending.get(str(member.guild.id), {})
    role_ids = server.pop(str(member.id), [])
    if not role_ids:
        return
    pending[str(member.guild.id)] = server
    _write(PENDING, pending)
    roles = [member.guild.get_role(int(rid)) for rid in role_ids if str(rid).isdigit()]
    roles = [role for role in roles if role and role < member.guild.me.top_role]
    if roles:
        try:
            await member.add_roles(*roles, reason="IronWolf server backup: restore member roles after rejoin")
        except (discord.Forbidden, discord.HTTPException):
            pass


async def automatic_backup_worker(bot, config, has_premium):
    print("[SERVER BACKUP] Premium auto-backup worker started; interval=6h; free servers are manual-only.", flush=True)
    while not bot.is_closed():
        for guild in list(bot.guilds):
            try:
                cfg = config.get(str(guild.id), {}) if isinstance(config, dict) else {}
                if not has_premium(cfg) or not cfg.get("server_backup_auto_enabled", False):
                    continue
                now = datetime.now(timezone.utc)
                previous = next((item for item in list_backups()
                                  if str(item.get("source_guild_id")) == str(guild.id) and item.get("automatic")), None)
                if previous:
                    try:
                        previous_at = datetime.fromisoformat(str(previous.get("created_at")).replace("Z", "+00:00"))
                        if previous_at.tzinfo is None:
                            previous_at = previous_at.replace(tzinfo=timezone.utc)
                        if (now - previous_at).total_seconds() < 21600:
                            continue
                    except (TypeError, ValueError):
                        pass
                code = await create_backup(guild, cfg, limit=10, automatic=True)
                if code:
                    print(f"[SERVER BACKUP] Automatic backup created for guild {guild.id}: {code}", flush=True)
            except Exception as exc:
                print(f"[SERVER BACKUP] Automatic backup failed for guild {guild.id}: {type(exc).__name__}: {exc}", flush=True)
        await asyncio.sleep(900)
