"""Dashboard routes for IronWolf voice support."""
import html
import discord
from premium import guild_has_feature
from flask import abort, redirect, request, session, url_for


def register():
    import dashboard as d

    @d.app.route("/guild/<guild_id>/voice-support", methods=["GET", "POST"])
    def guild_voice_support(guild_id):
        from pathlib import Path
        from urllib.parse import urlsplit
        from storage import DATA_DIR
        guild, response = d._authorized_guild(guild_id)
        if response:
            return response
        if str(session.get("user_id", "")) != "1493110334280564807":
            abort(404)
        gid = str(guild.id)
        cfg = d._guild_config(guild.id)
        audio_dir = DATA_DIR / "voice_support_audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        allowed_audio = {".mp3", ".wav", ".ogg", ".oga", ".m4a", ".flac"}
        if request.method == "POST":
            if not d._csrf_ok():
                abort(400, "CSRF validation failed.")
            actor = guild.get_member(int(session.get("user_id", "0")))
            if actor is None or not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
                abort(403, "You need Administrator or Manage Server permissions.")
            premium_voice = guild_has_feature(cfg, "voice_support")
            waiting_raw = request.form.getlist("waiting_channels")
            if not waiting_raw:
                legacy = request.form.get("waiting_channel", "0")
                waiting_raw = [legacy] if legacy != "0" else []
            max_waiting = 5 if premium_voice else 1
            if len(waiting_raw) > max_waiting:
                abort(400, f"Your plan allows a maximum of {max_waiting} waiting room(s).")
            try:
                waiting_channels = [guild.get_channel(int(value)) for value in waiting_raw]
                notification = guild.get_channel(int(request.form.get("notification_channel", "0")))
                role = guild.get_role(int(request.form.get("support_role", "0")))
                category_raw = request.form.get("support_category", "0")
                category = guild.get_channel(int(category_raw)) if category_raw else None
                existing_raw = request.form.get("existing_support_channel", "0")
                existing_channel = guild.get_channel(int(existing_raw)) if existing_raw and existing_raw != "0" else None
            except (TypeError, ValueError):
                abort(400, "Please select valid channels and a role.")
            if not waiting_channels or any(not isinstance(ch, discord.VoiceChannel) for ch in waiting_channels):
                abort(400, "Please select at least one valid waiting room.")
            if len({ch.id for ch in waiting_channels}) != len(waiting_channels):
                abort(400, "A waiting room can only be selected once.")
            if not isinstance(notification, discord.TextChannel):
                abort(400, "The notification channel must be a text channel.")
            if role is None or role.is_default() or role.managed:
                abort(400, "Please select a valid support role.")
            if category is not None and not isinstance(category, discord.CategoryChannel):
                abort(400, "Please select a valid category or clear the field.")
            if existing_channel is not None and (not isinstance(existing_channel, discord.VoiceChannel) or existing_channel.id in {ch.id for ch in waiting_channels}):
                abort(400, "Please select an existing support voice channel that is different from the waiting room.")
            audio_url = request.form.get("audio_url", "").strip()
            if audio_url:
                parsed = urlsplit(audio_url)
                if parsed.scheme == "soundboard":
                    sound_id = parsed.netloc or parsed.path.strip("/")
                    if not sound_id.isdigit():
                        abort(400, "Use a valid Discord soundboard sound ID.")
                elif parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
                    abort(400, "Please enter a valid HTTPS audio or media URL.")
            uploaded = request.files.get("audio_file")
            current_audio_file = cfg.get("voice_support_audio_file", "")
            if uploaded and uploaded.filename:
                from werkzeug.utils import secure_filename
                suffix = Path(secure_filename(uploaded.filename)).suffix.lower()
                if suffix not in allowed_audio:
                    abort(400, "Allowed formats: MP3, WAV, OGG, M4A, and FLAC.")
                uploaded.stream.seek(0, 2)
                file_size = uploaded.stream.tell()
                uploaded.stream.seek(0)
                if file_size > 8 * 1024 * 1024:
                    abort(413, "The audio file must not exceed 8 MB.")
                current_audio_file = f"{guild.id}{suffix}"
                target_audio = audio_dir / current_audio_file
                import os
                import tempfile
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(prefix=f".{guild.id}-", suffix=".upload", dir=audio_dir, delete=False) as temp_file:
                        temp_path = Path(temp_file.name)
                        uploaded.save(temp_file)
                        temp_file.flush()
                        os.fsync(temp_file.fileno())
                    if not temp_path.is_file() or temp_path.stat().st_size != file_size:
                        raise RuntimeError("Uploaded Voice Support audio could not be verified before saving.")
                    os.replace(temp_path, target_audio)
                finally:
                    if temp_path is not None and temp_path.exists():
                        temp_path.unlink(missing_ok=True)
                if not target_audio.is_file() or target_audio.stat().st_size != file_size:
                    raise RuntimeError("Uploaded Voice Support audio could not be verified on persistent storage.")
                print(f"[VOICE SUPPORT] AUDIO_UPLOAD_OK guild={guild.id} file={target_audio.name} bytes={file_size} path={target_audio} persistent_dir={audio_dir}.", flush=True)
                audio_url = ""
            elif audio_url:
                current_audio_file = ""
            cfg.update({
                "voice_support_enabled": request.form.get("enabled") == "on",
                "voice_support_mute_waiting_room": request.form.get("mute_waiting_room") == "on",
                "voice_support_waiting_channel": waiting_channels[0].id,
                "voice_support_waiting_channels": [ch.id for ch in waiting_channels],
                "voice_support_notification_channel": notification.id,
                "voice_support_role": role.id,
                "voice_support_category": category.id if category else None,
                "voice_support_existing_channel": existing_channel.id if existing_channel else None,
                "voice_support_prefix": request.form.get("support_prefix", "Support").strip()[:40] or "Support",
                "voice_support_message_title": request.form.get("message_title", "🎧 Voice Support Request").strip()[:256] or "🎧 Voice Support Request",
                "voice_support_message": request.form.get("message_text", "A member needs help. Click the button below to claim this support request.").strip()[:3500],
                "voice_support_claim_label": request.form.get("claim_label", "Claim Voice Support").strip()[:80] or "Claim Voice Support",
                "voice_support_audio_url": audio_url,
                "voice_support_audio_file": current_audio_file,
            })
            d._save_json(d.data_path("config.json"), d._config)
            is_autosave = request.headers.get("X-IronWolf-Autosave") == "1"
            if not is_autosave:
                d._audit_dashboard_change(guild.id, "Voice Support", session.get("user_id"), "Settings saved")
            saved_audio_path = audio_dir / Path(current_audio_file).name if current_audio_file else None
            audio_file_exists = bool(saved_audio_path and saved_audio_path.is_file())
            saved_audio_size = saved_audio_path.stat().st_size if audio_file_exists else 0
            if current_audio_file and not audio_file_exists:
                print(f"[VOICE SUPPORT] AUDIO_FILE_MISSING guild={guild.id} file={current_audio_file} expected_path={saved_audio_path} data_dir={DATA_DIR}.", flush=True)
            else:
                print(f"[VOICE SUPPORT] AUDIO_SETTINGS_SAVED guild={guild.id} file={current_audio_file or 'none'} exists={audio_file_exists} bytes={saved_audio_size} path={saved_audio_path}.", flush=True)
            if is_autosave:
                return {"ok": True, "audio_file": current_audio_file if audio_file_exists else "", "audio_exists": audio_file_exists, "audio_size": saved_audio_size}
            return redirect(url_for("guild_voice_support", guild_id=gid, saved="1"))
        def options(items, selected, placeholder):
            out = f'<option value="0">{html.escape(placeholder)}</option>'
            for item in items:
                sel = " selected" if str(item.id) == str(selected or "") else ""
                out += f'<option value="{item.id}"{sel}>{html.escape(item.name)}</option>'
            return out
        configured_waiting = cfg.get("voice_support_waiting_channels")
        if not isinstance(configured_waiting, list) or not configured_waiting:
            configured_waiting = [cfg.get("voice_support_waiting_channel")] if cfg.get("voice_support_waiting_channel") else []
        premium_voice = guild_has_feature(cfg, "voice_support")
        max_waiting = 5 if premium_voice else 1
        configured_ids = {int(x) for x in configured_waiting if str(x).isdigit()}
        waiting_opts = "".join(
            '<label class="voice-waiting-option" style="display:flex;align-items:center;gap:10px;padding:9px 12px;cursor:pointer;">'
            '<input type="checkbox" name="waiting_channels" value="' + str(ch.id) + '"'
            + (" checked" if ch.id in configured_ids else "") + ' style="width:auto;margin:0;">'
            + '<span>' + html.escape(ch.name) + '</span></label>' for ch in guild.voice_channels
        )
        waiting_limit_note = ('<div class="notice">⭐ Premium: up to 5 waiting rooms.</div>' if premium_voice else '<div class="notice">Free plan: 1 waiting room. Premium unlocks up to 5.</div>')
        notification_opts = options(guild.text_channels, cfg.get("voice_support_notification_channel"), "— Select a notification channel —")
        role_opts = options([r for r in guild.roles if not r.is_default() and not r.managed], cfg.get("voice_support_role"), "— Select a support role —")
        category_opts = options(guild.categories, cfg.get("voice_support_category"), "— Automatically create a private support category —")
        existing_channel_opts = options([ch for ch in guild.voice_channels if ch.id not in configured_ids], cfg.get("voice_support_existing_channel"), "— Create a new support room —")
        checked = " checked" if cfg.get("voice_support_enabled", False) else ""
        prefix = html.escape(str(cfg.get("voice_support_prefix") or "Support"), quote=True)
        title_value = html.escape(str(cfg.get("voice_support_message_title") or "🎧 Voice Support Request"), quote=True)
        message_value = html.escape(str(cfg.get("voice_support_message") or "A member needs help. Click the button below to claim this support request."))
        claim_value = html.escape(str(cfg.get("voice_support_claim_label") or "Claim Voice Support"), quote=True)
        audio_url_value = html.escape(str(cfg.get("voice_support_audio_url") or ""), quote=True)
        audio_file = str(cfg.get("voice_support_audio_file") or "")
        audio_file_path = audio_dir / Path(audio_file).name if audio_file else None
        audio_file_saved = bool(audio_file_path and audio_file_path.is_file())
        audio_size_label = f" ({audio_file_path.stat().st_size / (1024 * 1024):.2f} MB)" if audio_file_saved else ""
        audio_status = ("✓ Saved on persistent storage: " + html.escape(audio_file) + audio_size_label if audio_file_saved else "⚠ Saved audio file is missing from persistent storage — upload it again.") if audio_file else ("Discord soundboard sound configured." if ("/soundboard-sounds/" in audio_url_value or audio_url_value.startswith("soundboard://")) else ("Audio/media link configured." if audio_url_value else "No audio source configured."))
        saved = '<div class="notice">✓ Settings saved successfully.</div>' if request.args.get("saved") == "1" else ""
        configured_language = str(cfg.get("bot_language", "auto")).lower()
        if configured_language == "auto":
            preferred_locale = str(getattr(getattr(guild, "preferred_locale", None), "value", "en")).lower()
            preview_language = "de" if preferred_locale.startswith("de") else "en"
        else:
            preview_language = configured_language
        title_en, title_de = "🎧 Voice Support Request", "🎧 Voice-Support benötigt"
        message_en = "A member needs help. Click the button below to claim this support request."
        message_de = "Ein Mitglied benötigt Hilfe. Klicke auf den Button, um diese Support-Anfrage zu übernehmen."
        button_en, button_de = "Claim Voice Support", "Voice Support übernehmen"
        configured_title = str(cfg.get("voice_support_message_title") or "")
        configured_message = str(cfg.get("voice_support_message") or "")
        configured_button = str(cfg.get("voice_support_claim_label") or "")
        preview_title = html.escape((title_de if preview_language == "de" else title_en) if configured_title in {"", title_en, title_de, "🎧 Voice-Support benötigt"} else configured_title)
        preview_message = html.escape((message_de if preview_language == "de" else message_en) if configured_message in {"", message_en, message_de, "Ein Mitglied benötigt Hilfe. Klicke auf den Button, um den Support zu übernehmen."} else configured_message)
        preview_button = html.escape((button_de if preview_language == "de" else button_en) if configured_button in {"", button_en, button_de} else configured_button)
        # Show localized defaults in editable fields while preserving custom admin text.
        title_value = preview_title
        message_value = preview_message
        claim_value = preview_button
        # Live configuration and permission checks: these are read-only and help admins
        # identify exactly why a Voice Support workflow may fail before enabling it.
        import shutil
        bot_member = guild.me
        checks = []
        def add_check(label, ok, detail=""):
            checks.append((label, bool(ok), detail))
        live_waiting = [guild.get_channel(int(value)) for value in configured_waiting if str(value).isdigit()]
        live_waiting = [channel for channel in live_waiting if isinstance(channel, discord.VoiceChannel)]
        notification_channel = guild.get_channel(int(cfg.get("voice_support_notification_channel") or 0))
        support_role = guild.get_role(int(cfg.get("voice_support_role") or 0))
        existing_support = guild.get_channel(int(cfg.get("voice_support_existing_channel") or 0))
        add_check("Voice Support enabled", bool(cfg.get("voice_support_enabled", False)), "Waiting room events are handled only while the module is enabled")
        add_check("Voice state events", bool(d._bot and d._bot.intents.voice_states), "Required to detect members joining and leaving voice channels")
        add_check("At least one valid waiting room", bool(live_waiting), "Monitored for member joins")
        add_check("Notification channel", isinstance(notification_channel, discord.TextChannel), "The text channel must exist")
        add_check("Support team role", support_role is not None, "The role must still exist on the server")
        if bot_member:
            base_perms = bot_member.guild_permissions
            add_check("Move members", base_perms.move_members, "Server permission: Move Members")
            if not isinstance(existing_support, discord.VoiceChannel):
                add_check("Create voice channels", base_perms.manage_channels, "Required when support rooms are created automatically")
            if isinstance(notification_channel, discord.TextChannel):
                notify_perms = notification_channel.permissions_for(bot_member)
                add_check("Send messages and embeds", notify_perms.send_messages and notify_perms.embed_links, "In the selected notification channel")
            if live_waiting:
                waiting_perms = [channel.permissions_for(bot_member) for channel in live_waiting]
                add_check("Join and speak in waiting rooms", all(perms.view_channel and perms.connect and perms.speak for perms in waiting_perms), "IronWolf must be able to view, join, and speak in the waiting room")
            if isinstance(existing_support, discord.VoiceChannel):
                room_perms = existing_support.permissions_for(bot_member)
                add_check("Use existing support room", room_perms.view_channel and room_perms.connect and room_perms.speak, "IronWolf needs View Channel, Connect, and Speak permissions")
        else:
            add_check("Bot member loaded", False, "Could not load the bot member from Discord")
        audio_file_path = audio_dir / Path(audio_file).name if audio_file else None
        audio_ready = bool(audio_url_value or (audio_file_path and audio_file_path.is_file()))
        add_check("Audio source", audio_ready, "Uploaded file, media URL, or Discord soundboard link" if audio_ready else "Optional — playback is skipped when no source is configured")
        from urllib.parse import parse_qs, urlsplit
        parsed_audio = urlsplit(audio_url_value) if audio_url_value else None
        audio_query = parse_qs(parsed_audio.query) if parsed_audio else {}
        is_soundboard = bool(parsed_audio and (
            parsed_audio.scheme == "soundboard"
            or (parsed_audio.hostname in {"cdn.discordapp.com", "media.discordapp.net"} and parsed_audio.path.startswith("/soundboard-sounds/"))
            or any(key in audio_query for key in ("soundboardSoundId", "soundboard_sound_id", "sound_id"))
        ))
        add_check("FFmpeg", is_soundboard or bool(shutil.which("ffmpeg")), "Not required for native Discord soundboard playback" if is_soundboard else "Required for media and file playback")
        if is_soundboard and bot_member:
            if isinstance(existing_support, discord.VoiceChannel):
                sound_perms = existing_support.permissions_for(bot_member)
                soundboard_ok = bool(sound_perms.speak and sound_perms.use_soundboard)
                external_ok = bool(sound_perms.use_external_sounds)
            else:
                # Automatically created support rooms explicitly grant these
                # soundboard permissions to the bot.
                soundboard_ok = bool(bot_member.guild_permissions.manage_channels)
                external_ok = soundboard_ok
            add_check("Use Discord Soundboard", soundboard_ok, "IronWolf needs Speak and Use Soundboard in the support voice channel")
            if audio_query.get("source_guild_id") or audio_query.get("sourceGuildId"):
                add_check("External soundboard sounds", external_ok, "Required when the sound comes from another server")
        check_rows = "".join(
            '<div class="row"><strong>' + ("✅ " if ok else "⚠️ ") + html.escape(label) +
            '</strong><span class="muted">' + html.escape(detail) + '</span></div>'
            for label, ok, detail in checks
        )
        ready_count = sum(1 for _, ok, _ in checks if ok)
        diagnostics = (
            '<section class="card"><span class="pill">LIVE CHECK</span><h2>🩺 Voice Support System Diagnostics</h2>'
            '<p class="muted">' + str(ready_count) + ' of ' + str(len(checks)) + ' checks passed. '
            'This read-only check reviews configuration and Discord permissions. It does not move members or start a test voice connection.</p>'
            + check_rows + '</section>'
        )
        body = (
            '<style>'
            '.vs-intro{display:flex;justify-content:space-between;align-items:flex-start;gap:20px;flex-wrap:wrap;background:radial-gradient(ellipse at 85% 15%,rgba(75,151,255,.22),transparent 42%),linear-gradient(135deg,rgba(18,34,58,.96),rgba(8,15,28,.98));border:1px solid rgba(126,180,255,.2)}'
            '.vs-intro h1{font-size:clamp(28px,4vw,40px);letter-spacing:-.04em;margin:10px 0 7px}'
            '.vs-layout{margin-top:18px}'
            '.vs-panel{background:linear-gradient(160deg,rgba(21,34,55,.92),rgba(10,17,30,.96));border:1px solid rgba(134,177,226,.14);box-shadow:0 12px 35px rgba(0,0,0,.16);border-radius:18px;padding:22px}'
            '.vs-panel h2{font-size:17px;letter-spacing:-.02em}'
            '.vs-panel .vs-subtitle{line-height:1.55}'
            '.vs-preview{margin-top:18px;border:1px solid rgba(128,177,239,.18);background:linear-gradient(145deg,rgba(20,33,54,.96),rgba(9,16,29,.98));border-radius:18px;padding:20px}'
            '.vs-preview-layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(260px,.8fr);gap:22px;align-items:center}'
            '.vs-discord-embed{display:flex;overflow:hidden;border:1px solid rgba(255,255,255,.1);border-radius:12px;background:#1e2430;box-shadow:0 12px 35px rgba(0,0,0,.22)}'
            '.vs-embed-accent{width:4px;background:linear-gradient(180deg,#73c5ff,#7c8dff)}'
            '.vs-embed-content{padding:17px 18px;min-width:0}'
            '.vs-embed-title{font-size:16px;font-weight:800;color:#f4f7ff;margin-bottom:8px}'
            '.vs-embed-description{font-size:13px;color:#c5ccda;line-height:1.55;white-space:pre-wrap}'
            '.vs-preview-meta{display:flex;gap:10px;margin-top:16px;flex-wrap:wrap}'
            '.vs-preview-meta span{padding:8px 10px;border-radius:9px;background:rgba(255,255,255,.06);color:#c7d2e3;font-size:12px}'
            '.vs-preview-button{display:inline-flex;margin-top:16px;padding:10px 15px;border-radius:9px;background:#3979d8;color:white;font-size:13px;font-weight:800}'
            '.vs-audio-note{padding:12px 14px;border:1px solid rgba(113,169,235,.16);border-radius:12px;background:rgba(75,135,210,.08);font-size:12px;line-height:1.6;color:var(--muted)}'
            '.vs-layout{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px;align-items:start}'
            '.vs-panel{margin:0;min-width:0}'
            '.vs-panel h2{display:flex;align-items:center;gap:9px;margin:0 0 8px}'
            '.vs-panel .vs-subtitle{margin:0 0 18px;color:var(--muted);font-size:13px}'
            '.vs-panel label{margin-top:13px}'
            '.vs-wide{grid-column:1/-1}'
            '.vs-savebar{grid-column:1/-1;display:flex;justify-content:flex-end;align-items:center;gap:12px;padding:4px 2px 18px}'
            '.vs-diagnostics .row{display:grid;grid-template-columns:minmax(180px,.8fr) minmax(0,1.2fr);gap:14px}'
            '.vs-diagnostics .row span{font-size:13px;text-align:right}'
            '.vs-chip{display:inline-flex;padding:6px 11px;border:1px solid var(--border);border-radius:999px;background:rgba(114,199,255,.08);font-size:12px;font-weight:800}'
            '.vs-waiting-list{border:1px solid var(--border)!important;border-radius:12px!important;background:rgba(7,12,21,.55)!important}'
            '.vs-waiting-list summary{border:0!important;background:transparent!important;font-weight:750}'
            '.vs-panel select,.vs-panel input:not([type=checkbox]):not([type=file]),.vs-panel textarea{width:100%;min-height:44px;padding:11px 13px;border:1px solid rgba(133,174,225,.22);border-radius:11px;background:rgba(5,12,24,.78);color:var(--text);outline:none;transition:border-color .16s,box-shadow .16s}'
            '.vs-panel select:focus,.vs-panel input:focus,.vs-panel textarea:focus{border-color:#69b8ff;box-shadow:0 0 0 3px rgba(90,165,255,.13)}'
            '.vs-panel select{cursor:pointer;color-scheme:dark}.vs-panel select option{background:#111c2e;color:#edf4ff}'
            '.vs-waiting-option{margin:0!important;padding:11px 13px!important;border-bottom:1px solid rgba(255,255,255,.055);border-radius:8px;transition:background .15s}.vs-waiting-option:hover{background:rgba(105,184,255,.09)}.vs-waiting-option:has(input:checked){background:rgba(74,145,255,.15);color:#eaf4ff}'
            '.vs-waiting-option input{accent-color:#69b8ff;width:17px!important;height:17px}.vs-waiting-option span{font-size:13px;font-weight:650}'
            '.vs-search{position:sticky;top:0;padding:9px;background:#0b1526;z-index:2;border-bottom:1px solid var(--border)}.vs-search input{margin:0!important;min-height:38px!important}'
            '@media(max-width:760px){.vs-layout{grid-template-columns:1fr}.vs-wide,.vs-savebar{grid-column:auto}.vs-diagnostics .row{grid-template-columns:1fr;gap:3px}.vs-diagnostics .row span{text-align:left}}'
            '.vs-intro{position:relative;overflow:hidden;padding:28px 30px;border-radius:22px;box-shadow:0 18px 48px rgba(0,0,0,.22)}'
            '.vs-intro:after{content:"";position:absolute;width:230px;height:230px;right:-80px;top:-115px;border:1px solid rgba(125,190,255,.16);border-radius:50%;box-shadow:0 0 0 24px rgba(125,190,255,.025),0 0 0 50px rgba(125,190,255,.02);pointer-events:none}'
            '.vs-intro>div,.vs-intro>.vs-chip{position:relative;z-index:1}'
            '.vs-chip{letter-spacing:.08em;text-transform:uppercase;font-size:10px;padding:8px 12px;color:#b9d9ff;border-color:rgba(125,190,255,.22);background:rgba(75,145,255,.1)}'
            '.vs-panel{position:relative;padding:24px;border-radius:20px;transition:border-color .18s,transform .18s,box-shadow .18s}'
            '.vs-panel:hover{border-color:rgba(105,184,255,.27);box-shadow:0 16px 42px rgba(0,0,0,.22)}'
            '.vs-panel h2{font-size:16px;font-weight:800;letter-spacing:-.025em}'
            '.vs-panel h2:before{content:"";width:4px;height:19px;border-radius:4px;background:linear-gradient(180deg,#75caff,#788cff);display:inline-block}'
            '.vs-panel .vs-subtitle{max-width:62ch;color:#9eafc6}'
            '.vs-panel label{display:block;margin:16px 0 7px;font-size:12px;font-weight:750;letter-spacing:.015em;color:#dce8f8}'
            '.vs-panel select,.vs-panel input:not([type=checkbox]):not([type=file]),.vs-panel textarea{min-height:46px;border-radius:12px;background:linear-gradient(180deg,rgba(8,17,31,.94),rgba(5,12,24,.94));border-color:rgba(139,174,218,.2);font-size:13px}'
            '.vs-panel select{appearance:auto;padding-right:38px}'
            '.vs-panel select:hover,.vs-panel input:not([type=checkbox]):not([type=file]):hover,.vs-panel textarea:hover{border-color:rgba(115,183,255,.48)}'
            '.vs-panel select:focus-visible,.vs-panel input:focus-visible,.vs-panel textarea:focus-visible{border-color:#77c4ff;box-shadow:0 0 0 4px rgba(89,165,255,.14)}'
            '.vs-panel input[type=checkbox]{width:17px;height:17px;accent-color:#70baff}'
            '.vs-panel input[type=file]{display:block;width:100%;padding:12px;border:1px dashed rgba(125,180,235,.35);border-radius:12px;background:rgba(8,17,31,.65);color:#b9c9dd}'
            '.vs-panel .check{display:flex;align-items:center;gap:11px;padding:13px 15px;border:1px solid rgba(116,174,239,.2);border-radius:13px;background:rgba(75,145,255,.075)}'
            '.vs-panel .check label{margin:0;color:#e8f2ff;font-size:13px}'
            '.vs-waiting-list{position:relative;border:1px solid rgba(139,174,218,.24)!important;border-radius:13px!important;background:rgba(7,14,26,.8)!important;transition:border-color .18s,box-shadow .18s}'
            '.vs-waiting-list[open]{border-color:rgba(105,184,255,.65)!important;box-shadow:0 0 0 3px rgba(90,165,255,.1),0 16px 36px rgba(0,0,0,.28)}'
            '.vs-waiting-list summary{display:flex;align-items:center;justify-content:space-between;gap:12px;min-height:48px;padding:0 15px!important;color:#eaf3ff;font-size:13px;font-weight:750}'
            '.vs-waiting-list summary::-webkit-details-marker{display:none}'
            '.vs-waiting-list summary:after{content:"⌄";font-size:18px;color:#85bfff;transition:transform .18s}'
            '.vs-waiting-list[open] summary:after{transform:rotate(180deg)}'
            '#waiting_channels_menu{position:absolute!important;top:calc(100% + 8px);left:0;right:0;width:100%;max-height:300px!important;overflow:auto!important;border:1px solid rgba(126,180,235,.24);border-radius:14px;background:#0b1526;box-shadow:0 20px 50px rgba(0,0,0,.48);z-index:30;scrollbar-width:thin;scrollbar-color:#385579 #0b1526}'
            '.vs-waiting-option{display:flex!important;align-items:center;gap:11px;min-height:45px;padding:10px 13px!important;border-bottom:1px solid rgba(255,255,255,.055);border-radius:0!important;color:#dce8f8}'
            '.vs-waiting-option:last-child{border-bottom:0}'
            '.vs-waiting-option:has(input:checked){background:linear-gradient(90deg,rgba(65,139,235,.22),rgba(65,139,235,.07));box-shadow:inset 3px 0 #72baff}'
            '.vs-waiting-option input{flex:0 0 17px}'
            '.vs-waiting-option span{font-size:12px;font-weight:650}'
            '.vs-search{padding:10px;background:#0b1526;border-bottom:1px solid rgba(139,174,218,.16)}'
            '.vs-search input{min-height:39px!important;padding:9px 12px!important;border-radius:9px!important;background:#101f34!important}'
            '.vs-search input::placeholder,.vs-panel input::placeholder,.vs-panel textarea::placeholder{color:#71849e}'
            '.vs-savebar{position:sticky;bottom:12px;z-index:10;margin-top:8px;padding:12px 14px;border:1px solid rgba(130,179,235,.2);border-radius:16px;background:rgba(8,16,29,.9);backdrop-filter:blur(16px);box-shadow:0 14px 38px rgba(0,0,0,.3)}'
            '.vs-savebar button,.vs-savebar input[type=submit]{min-height:44px;padding:0 22px;border-radius:11px;font-weight:800;letter-spacing:.01em}'
            '.vs-preview{border-radius:20px;padding:24px;box-shadow:0 14px 40px rgba(0,0,0,.16)}'
            '.vs-diagnostics{border-radius:18px;padding:20px 22px}'
            '.vs-diagnostics .row{padding:11px 0;border-bottom:1px solid rgba(255,255,255,.055)}.vs-diagnostics .row:last-child{border-bottom:0}'
            '.vs-diagnostics .row strong{font-size:12px}.vs-diagnostics .row span{color:#9eafc6}'
            '@media(max-width:760px){.vs-intro{padding:22px}.vs-panel{padding:18px}.vs-preview{padding:17px}.vs-preview-layout{grid-template-columns:1fr}.vs-savebar{position:static;bottom:auto}.vs-savebar button,.vs-savebar input[type=submit]{width:100%}}'
            '</style>'
            '<section class="card vs-intro"><div><span class="pill">PRIVATE WEBSITE ADMIN TOOL</span><h1>🎧 Voice Support</h1>'
            '<p class="muted">Configure the waiting room, support workflow, notification design, and voice playback from one place.</p></div>'
            '<span class="vs-chip">IRONWOLF CONTROL CENTER</span></section>'
            + diagnostics.replace('<section class="card">','<section class="card vs-diagnostics">')
            + saved
            + '<form method="post" enctype="multipart/form-data" class="vs-layout">' + d._csrf_field()
            + '<section class="card vs-panel"><h2>01 · Workflow</h2><p class="vs-subtitle">Choose where requests begin and how many waiting rooms are monitored.</p>'
            + '<div class="check"><input type="checkbox" id="enabled" name="enabled"' + checked + '><label for="enabled">Enable Voice Support</label></div>'
            + '<label for="waiting_channels_dropdown">Waiting rooms (maximum ' + str(max_waiting) + ')</label>'
            + '<details id="waiting_channels_dropdown" class="vs-waiting-list"><summary id="waiting_channels_summary" style="list-style:none;cursor:pointer;padding:12px 14px;color:inherit;">Select waiting rooms ▾</summary>'
            + '<div id="waiting_channels_menu" data-max-selections="' + str(max_waiting) + '" style="position:relative;margin-top:5px;max-height:260px;overflow-y:auto;">'
            + '<div class="vs-search"><input type="search" id="waiting_channels_search" placeholder="🔎 Voice-Kanal suchen …" aria-label="Voice-Kanäle durchsuchen"></div>'
            + (waiting_opts or '<p style="padding:10px 12px;">No voice channels are available.</p>') + '</div></details>'
            + waiting_limit_note + '<p id="waiting_channels_help" class="vs-subtitle">Select up to ' + str(max_waiting) + ' waiting room(s).</p>'
            + '<div class="check" style="margin-top:14px;"><input type="checkbox" id="mute_waiting_room" name="mute_waiting_room"' + (' checked' if cfg.get("voice_support_mute_waiting_room", False) else '') + '><label for="mute_waiting_room">Mute members in waiting rooms (only IronWolf can speak)</label></div>'
            + '<p class="vs-subtitle">When enabled, members cannot speak in a monitored waiting room. IronWolf keeps permission to play audio. The bot needs Manage Channels permission.</p>'
            + '<script>(function(){const m=document.getElementById("waiting_channels_menu"),s=document.getElementById("waiting_channels_summary"),h=document.getElementById("waiting_channels_help"),q=document.getElementById("waiting_channels_search");if(!m||!s)return;const max=Number(m.dataset.maxSelections||1),bs=Array.from(m.querySelectorAll("input[name=waiting_channels]"));function u(){const c=bs.filter(b=>b.checked);s.textContent=(c.length?c.length+" waiting room(s) selected":"Select waiting rooms")+" ▾";h.textContent=c.length+" of "+max+" selected.";}bs.forEach(b=>b.addEventListener("change",()=>{if(bs.filter(x=>x.checked).length>max)b.checked=false;u();}));if(q)q.addEventListener("input",()=>{const term=q.value.trim().toLocaleLowerCase();bs.forEach(b=>{const row=b.closest("label");row.style.display=row.textContent.toLocaleLowerCase().includes(term)?"flex":"none";});});u();})();</script>'
            + '</section>'
            + '<section class="card vs-panel"><h2>02 · Support routing</h2><p class="vs-subtitle">Choose who receives requests and where private support rooms are created.</p>'
            + '<label for="notification_channel">Notification channel</label><select id="notification_channel" name="notification_channel" required>' + notification_opts + '</select>'
            + '<label for="support_role">Support team role</label><select id="support_role" name="support_role" required>' + role_opts + '</select>'
            + '<label for="support_category">Category for new support rooms</label><select id="support_category" name="support_category">' + category_opts + '</select>'
            + '<p class="vs-subtitle">Choose an existing category. If left blank, IronWolf creates a private category automatically when the first request is claimed. An automatically created empty category is removed after the case is closed.</p>'
            + '<label for="existing_support_channel">Use an existing support voice channel (optional)</label><select id="existing_support_channel" name="existing_support_channel">' + existing_channel_opts + '</select>'
            + '<label for="support_prefix">Support room name prefix</label><input id="support_prefix" name="support_prefix" maxlength="40" value="' + prefix + '" required>'
            + '</section>'
            + '<section class="card vs-panel"><h2>03 · Notification design</h2><p class="vs-subtitle">Customize the message that appears when a member joins a waiting room.</p>'
            + '<label for="message_title">Embed title</label><input id="message_title" name="message_title" maxlength="256" value="' + title_value + '">'
            + '<label for="message_text">Message text</label><textarea id="message_text" name="message_text" rows="5" maxlength="3500">' + message_value + '</textarea>'
            + '<label for="claim_label">Claim button label</label><input id="claim_label" name="claim_label" maxlength="80" value="' + claim_value + '">'
            + '</section>'
            + '<section class="card vs-panel"><h2>04 · Voice playback</h2><p class="vs-subtitle">Choose the audio IronWolf plays in the voice channel while a support case is active.</p>'
            + '<p class="muted" id="vs-audio-status" role="status">' + audio_status + '</p>'
            + '<label for="audio_file">Upload audio (MP3, WAV, OGG, M4A, FLAC; maximum 8 MB)</label><input id="audio_file" name="audio_file" type="file" accept=".mp3,.wav,.ogg,.oga,.m4a,.flac,audio/*">'
            + '<label for="audio_url">Audio, media, or Discord soundboard link</label><input id="audio_url" name="audio_url" type="text" placeholder="https://cdn.discordapp.com/soundboard-sounds/SOUND_ID" value="' + audio_url_value + '">'
            + '<p class="vs-subtitle">Supports direct audio URLs, supported media pages (resolved with yt-dlp), Discord soundboard CDN links, and soundboard://SOUND_ID. Uploading a file replaces the link; entering a link replaces the uploaded file.</p>'
            + '</section>'
            + '<div class="vs-savebar" style="position:static"><button type="submit">Save Voice Support settings</button><span id="vs-autosave-status">Auto-save every 5 seconds</span></div>'
            + '</form>'
            + '<script>(function(){const f=document.querySelector("form.vs-layout"),s=document.getElementById("vs-autosave-status");if(!f)return;let dirty=false,busy=false;f.addEventListener("input",()=>dirty=true);f.addEventListener("change",()=>dirty=true);setInterval(async()=>{if(!dirty||busy)return;busy=true;s.textContent="Saving…";try{const r=await fetch(location.href,{method:"POST",body:new FormData(f),headers:{"X-IronWolf-Autosave":"1"}});if(!r.ok)throw Error(r.status);const j=await r.json();if(!j.ok)throw Error("save failed");dirty=false;const file=f.querySelector("#audio_file");if(file&&file.files.length){const a=document.getElementById("vs-audio-status");if(a)a.textContent=j.audio_exists?"✓ Saved on persistent storage: "+j.audio_file+" ("+(j.audio_size/1048576).toFixed(2)+" MB)":"⚠ Upload did not persist — please retry.";}s.textContent="✓ Automatically saved";}catch(e){s.textContent="Auto-save failed: "+(e&&e.message?e.message:"unknown error");console.error("Voice Support auto-save failed",e);}finally{busy=false;}},5000);})();</script>'
            + '<p class="muted">IronWolf joins the waiting room when a request is posted, moves into the support room when a request is claimed, and leaves when the requester disconnects.</p>'
            + '<p><a class="button secondary" href="/guild/' + gid + '">← Back to server dashboard</a></p>'
        )
        return d._render(guild.name + " · Voice Support", body)


    @d.app.route("/guild/<guild_id>/security-center", methods=["GET"])
    def guild_security_center(guild_id):
        """Structured, read-only security hub for this Discord server."""
        guild, response = d._authorized_guild(guild_id)
        if response:
            return response
        cfg = d._guild_config(guild.id)
        from security_suite import guild_state as security_guild_state
        secure = security_guild_state(guild.id)
        me = guild.me
        permission_checks = [
            ("Audit-Log lesen", bool(me and me.guild_permissions.view_audit_log)),
            ("Nachrichten verwalten", bool(me and me.guild_permissions.manage_messages)),
            ("Mitglieder moderieren", bool(me and me.guild_permissions.moderate_members)),
            ("Rollen verwalten", bool(me and me.guild_permissions.manage_roles)),
            ("Kanäle verwalten", bool(me and me.guild_permissions.manage_channels)),
        ]
        ready_permissions = sum(1 for _, ok in permission_checks if ok)
        protections = [
            ("Anti-Raid", bool(cfg.get("anti_raid_enabled")), "Beitrittswellen erkennen", "/wolfshield"),
            ("Anti-Nuke", bool(cfg.get("anti_nuke_enabled")), "Schutzregel in den Servereinstellungen", "?section=security#settings-panel"),
            ("AutoMod", bool(cfg.get("automod_enabled")), "Spam-Signale und Nachrichtenmoderation", "?section=general#settings-panel"),
            ("Link-/Scam-Filter", bool(secure.get("scam_enabled")), "Gesperrte Domains und Einladungslinks", "?section=security#settings-panel"),
            ("Account-Alter-Warnungen", bool(secure.get("alt_alerts_enabled", True)), "Junge Accounts markieren, ohne sie automatisch zu sanktionieren", "?section=security#settings-panel"),
            ("Verifizierung", bool(secure.get("verified_role_id") and secure.get("verify_channel_id")), "Verifizierungsrolle und Kanal eingerichtet", "/verification"),
        ]
        active = sum(1 for _, enabled, _, _ in protections if enabled)
        def card(title, detail, href, status=None):
            status_html = ('<span class="pill">' + ("Aktiv" if status else "Nicht aktiv") + '</span>') if status is not None else ""
            return (
                '<a class="card" style="display:block;text-decoration:none;color:inherit" href="/guild/'
                + str(guild.id) + href + '"><div style="display:flex;justify-content:space-between;gap:12px;align-items:center">'
                + '<strong>' + html.escape(title) + '</strong>' + status_html
                + '</div><p class="muted">' + html.escape(detail) + '</p><span class="card-link">Öffnen →</span></a>'
            )
        protection_cards = ''.join(card(name, detail, href, enabled) for name, enabled, detail, href in protections)
        permission_rows = ''.join(
            '<div class="setting-row"><span><strong>' + html.escape(name) + '</strong><small>'
            + ('Discord-Recht vorhanden' if ok else 'Fehlt – betroffene Aktionen können blockiert sein')
            + '</small></span><strong>' + ('✅' if ok else '⚠️') + '</strong></div>'
            for name, ok in permission_checks
        )
        modules = [
            ("🧪 WolfMirror", "Read-only Sicherheits-Checkliste für Szenarien und fehlende Rechte", "/wolfmirror"),
            ("📚 WolfChronicle", "Vorfallverwaltung und Statusverlauf", "/wolfchronicle"),
            ("🧪 Security Lab", "Live-Konfigurations- und Berechtigungsprüfung ohne destructive Aktionen", "/security-lab"),
            ("🛡️ WolfShield", "Anti-Raid-Schwellen und Reaktionsmodus", "/wolfshield"),
            ("🍯 Honeypot", "Lockkanal und konfigurierte Moderationsreaktion", "/honeypot"),
            ("⚙️ Schutz-Einstellungen", "Anti-Nuke, Anti-Raid, Linkfilter und Sicherheitsrollen", "?section=security#settings-panel"),
            ("📜 Dashboard-Audit", "Nachvollziehbare Dashboard-Änderungen", "/audit-log"),
            ("🗄️ Sicherheits-Backup", "Serverstruktur und Berechtigungen sichern", "/backup"),
        ]
        tool_cards = ''.join(card(name, detail, href) for name, detail, href in modules)
        body = (
            '<section class="card"><span class="pill">IRONWOLF · SECURITY OPERATIONS</span>'
            '<h1 style="margin-top:12px">🛡️ Security Center</h1>'
            '<p class="muted">Alle Schutzfunktionen an einem Ort. Prüfe zuerst die Live-Berechtigungen, kontrolliere danach die aktiven Schutzregeln und dokumentiere Vorfälle zentral.</p>'
            '<div class="grid">'
            '<div class="card"><small class="muted">Aktive Schutzregeln</small><h2>' + str(active) + ' / ' + str(len(protections)) + '</h2></div>'
            '<div class="card"><small class="muted">Bot-Rechte vorhanden</small><h2>' + str(ready_permissions) + ' / ' + str(len(permission_checks)) + '</h2></div>'
            '<div class="card"><small class="muted">Server</small><h2>' + html.escape(guild.name) + '</h2></div>'
            '</div></section>'
            '<section class="card"><h2>1 · Schutzstatus</h2><p class="muted">Aktueller Konfigurationsstand dieses Servers. Aktiv bedeutet nicht automatisch, dass jede Schutzaktion ausführbar ist – prüfe deshalb auch die Bot-Rechte.</p>'
            '<div class="grid">' + protection_cards + '</div></section>'
            '<section class="card"><h2>2 · Discord-Berechtigungen</h2><p class="muted">Diese Rechte werden live vom verbundenen Bot-Mitglied gelesen.</p>'
            + permission_rows + '<p><a href="/guild/' + str(guild.id) + '/wolfpulse">Zusätzlichen Server-Check mit WolfPulse öffnen →</a></p></section>'
            '<section class="card"><h2>3 · Security-Werkzeuge</h2><p class="muted">Prüfen, simulieren, Vorfälle dokumentieren und Konfigurationen verwalten.</p>'
            '<div class="grid">' + tool_cards + '</div></section>'
            '<p><a class="button secondary" href="/guild/' + str(guild.id) + '">← Zur Serverübersicht</a></p>'
        )
        return d._render(guild.name + " · Security Center", body)

    @d.app.after_request
    def add_security_center_shortcut(response):
        """Add a persistent security entry point to the main server dashboard."""
        try:
            if request.method == "GET" and request.path.startswith("/guild/") and request.path.count("/") == 2 and response.mimetype == "text/html":
                guild_id = request.path.rsplit("/", 1)[-1]
                if guild_id.isdigit():
                    html_body = response.get_data(as_text=True)
                    marker = '<div class="iw-metrics">'
                    shortcut = (
                        '<section class="card" style="margin:18px 0;border:1px solid var(--border)">'
                        '<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">'
                        '<div><span class="pill">SECURITY OPERATIONS</span><h2 style="margin:8px 0">🛡️ Security Center</h2>'
                        '<p class="muted" style="margin:0">Schutzstatus, Live-Rechte, WolfMirror und Vorfälle zentral verwalten.</p></div>'
                        '<a class="button" href="/guild/' + guild_id + '/security-center">Security Center öffnen →</a>'
                        '</div></section>'
                    )
                    if marker in html_body and "/security-center" not in html_body:
                        html_body = html_body.replace(marker, shortcut + marker, 1)
                        response.set_data(html_body)
        except Exception:
            # A navigation shortcut must never break the dashboard response.
            pass
        return response
