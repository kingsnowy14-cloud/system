# IronWolf Website Builder

This is a standalone website-builder service. It shares the repository with IronWolf but runs independently from the Control Center.

## Railway service

- Service: `system`
- Start command: `python website_builder.py`
- Health check: `/healthz`
- Port: `PORT` (local fallback: `8081`)
- Persistent data: Railway volume mounted at `/data`
- Public app: `https://ironwolf-build.up.railway.app`

## Discord OAuth2 setup (one-time)

In the Discord Developer Portal, open the same application used by IronWolf and add this exact OAuth2 redirect URI:

```text
https://ironwolf-build.up.railway.app/callback
```

The builder uses the existing Discord application ID and secret through Railway service references. It requests only `identify` and `guilds`. The user must have Administrator or Manage Server permissions, and IronWolf must currently be installed in that guild.

## Service-to-service bot check

The worker exposes `/internal/website-builder/guilds`, protected by `WEBSITE_BUILDER_API_TOKEN`. Set the same long random token on the worker and the builder. The endpoint returns only the guild IDs currently cached by the running bot.

## Features

- Discord login and server selection
- Per-user, per-server website projects
- AI-assisted first draft from a natural-language brief (Gemini, if configured)
- Editor for title, subtitle, text, button, link and accent color
- Private preview and public publish/unpublish
- SQLite project storage on the dedicated persistent volume

Generated content is stored as data and escaped before display. User-submitted code is never executed.

## Important

The OAuth redirect URI must be added in Discord Developer Portal before Discord login can complete. Never put Discord tokens or API keys in GitHub; keep them in Railway Variables.
