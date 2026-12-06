"""Persistent, per-guild Discord server backup-code storage.

The manager stores a structural snapshot (roles, channels, permission overwrites,
and the guild's IronWolf configuration) on the configured persistent data volume.
It deliberately does not attempt to recreate Discord resources here; restoration
must be performed by the bot command after validating permissions and the code.
"""
from __future__ import annotations

import json
import secrets
import string
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from storage import data_path

_LOCK = threading.RLock()
_STORE_NAME = "server_backups.json"


def _read_store() -> dict[str, Any]:
    path = data_path(_STORE_NAME)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"backups": []}
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read server backup storage: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("backups"), list):
        return {"backups": []}
    return payload


def _write_store(payload: dict[str, Any]) -> None:
    path = data_path(_STORE_NAME)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError as exc:
        raise RuntimeError(f"Could not persist server backup storage: {exc}") from exc


def _permission_overwrites(channel: Any) -> list[dict[str, Any]]:
    result = []
    for target, overwrite in getattr(channel, "overwrites", {}).items():
        allow, deny = overwrite.pair()
        result.append({
            "target_id": str(getattr(target, "id", "")),
            "target_type": "role" if getattr(target, "name", None) is not None and target.__class__.__name__ == "Role" else "member",
            "allow": allow.value,
            "deny": deny.value,
        })
    return result


def _channel_snapshot(channel: Any) -> dict[str, Any]:
    data = {
        "id": str(channel.id),
        "name": str(channel.name),
        "type": str(getattr(channel, "type", "unknown")),
        "position": int(getattr(channel, "position", 0)),
        "category_id": str(getattr(channel, "category_id", "") or ""),
        "overwrites": _permission_overwrites(channel),
    }
    for field in ("topic", "slowmode_delay", "nsfw", "bitrate", "user_limit", "rtc_region"):
        value = getattr(channel, field, None)
        if value is not None:
            data[field] = value
    return data


async def create_backup(guild: Any, cfg: dict[str, Any], limit: int = 5, automatic: bool = False) -> str:
    """Create a structural snapshot and return its one-time shareable code."""
    if guild is None or not getattr(guild, "id", None):
        raise ValueError("A valid Discord server is required.")
    limit = max(1, min(int(limit), 50))
    guild_id = str(guild.id)

    with _LOCK:
        store = _read_store()
        existing = [item for item in store["backups"] if str(item.get("guild_id")) == guild_id]
        if len(existing) >= limit:
            raise ValueError(f"This server has reached its limit of {limit} backup codes. Delete an older code first.")

    # Discord objects are read on the bot event loop; no Discord calls are made
    # while the file lock is held.
    roles = []
    for role in sorted(getattr(guild, "roles", []), key=lambda item: getattr(item, "position", 0)):
        if getattr(role, "is_default", lambda: False)():
            continue
        roles.append({
            "id": str(role.id),
            "name": str(role.name),
            "permissions": int(role.permissions.value),
            "color": int(role.color.value),
            "hoist": bool(role.hoist),
            "mentionable": bool(role.mentionable),
            "position": int(role.position),
        })

    channels = [_channel_snapshot(channel) for channel in sorted(
        getattr(guild, "channels", []),
        key=lambda item: (getattr(item, "position", 0), str(getattr(item, "name", ""))),
    )]

    config_snapshot = dict(cfg) if isinstance(cfg, dict) else {}
    # Do not copy tokens or credential-like values into a portable backup.
    for key in list(config_snapshot):
        if any(secret_word in str(key).lower() for secret_word in ("token", "secret", "password", "api_key", "oauth")):
            config_snapshot.pop(key, None)

    created_at = datetime.now(timezone.utc).isoformat()
    alphabet = string.ascii_uppercase + string.digits
    snapshot = {
        "guild_id": guild_id,
        "guild_name": str(getattr(guild, "name", "Discord server")),
        "created_at": created_at,
        "automatic": bool(automatic),
        "roles": roles,
        "channels": channels,
        "config": config_snapshot,
        "member_count": int(getattr(guild, "member_count", 0) or 0),
    }
    code = ""
    with _LOCK:
        store = _read_store()
        existing = [item for item in store["backups"] if str(item.get("guild_id")) == guild_id]
        if len(existing) >= limit:
            raise ValueError(f"This server has reached its limit of {limit} backup codes. Delete an older code first.")
        known = {str(item.get("code", "")) for item in store["backups"]}
        for _ in range(20):
            candidate = "IW-" + "".join(secrets.choice(alphabet) for _ in range(10))
            if candidate not in known:
                code = candidate
                break
        if not code:
            raise RuntimeError("Could not generate a unique backup code. Please try again.")
        store["backups"].append({
            "code": code,
            "guild_id": guild_id,
            "guild_name": snapshot["guild_name"],
            "created_at": created_at,
            "automatic": bool(automatic),
            "channel_count": len(channels),
            "role_count": len(roles),
            "member_count": snapshot["member_count"],
            "used_at": None,
            "snapshot": snapshot,
        })
        _write_store(store)
    print(f"[SERVER BACKUP] Created backup {code} for guild {guild_id}: {len(channels)} channels, {len(roles)} roles.", flush=True)
    return code


def list_backups(guild_id: int | str) -> list[dict[str, Any]]:
    """Return backup metadata for one guild, newest first; snapshots stay private."""
    key = str(guild_id)
    with _LOCK:
        store = _read_store()
        records = [
            {field: value for field, value in item.items() if field != "snapshot"}
            for item in store["backups"]
            if str(item.get("guild_id")) == key
        ]
    return sorted(records, key=lambda item: str(item.get("created_at", "")), reverse=True)


def get_backup(code: str) -> dict[str, Any] | None:
    """Return a stored snapshot for a code; callers must enforce destination permissions."""
    normalized = str(code or "").strip().upper()
    with _LOCK:
        store = _read_store()
        for item in store["backups"]:
            if secrets.compare_digest(str(item.get("code", "")), normalized):
                return dict(item)
    return None


def mark_backup_used(code: str, used_in_guild_id: int | str, used_in_guild_name: str = "") -> bool:
    """Mark a code as redeemed without deleting its audit metadata."""
    normalized = str(code or "").strip().upper()
    with _LOCK:
        store = _read_store()
        for item in store["backups"]:
            if secrets.compare_digest(str(item.get("code", "")), normalized):
                item["used_at"] = datetime.now(timezone.utc).isoformat()
                item["used_in_guild_id"] = str(used_in_guild_id)
                item["used_in_guild_name"] = str(used_in_guild_name)[:100]
                _write_store(store)
                return True
    return False


def delete_backup(code: str, guild_id: int | str | None = None) -> bool:
    """Delete a code, optionally requiring it to belong to the supplied guild."""
    normalized = str(code or "").strip().upper()
    if not normalized:
        return False
    with _LOCK:
        store = _read_store()
        before = len(store["backups"])
        store["backups"] = [
            item for item in store["backups"]
            if not (
                secrets.compare_digest(str(item.get("code", "")), normalized)
                and (guild_id is None or str(item.get("guild_id")) == str(guild_id))
            )
        ]
        if len(store["backups"]) == before:
            return False
        _write_store(store)
        return True
