"""Guild-aware localization for all Discord message delivery paths."""
from functools import wraps
import asyncio


def _guild_id(owner, bot):
    value = getattr(owner, "guild_id", None)
    if value:
        return int(value)
    guild = getattr(owner, "guild", None)
    if guild is not None:
        return int(guild.id)
    parent = getattr(owner, "_parent", None)
    value = getattr(parent, "guild_id", None)
    if value:
        return int(value)
    channel_id = getattr(owner, "channel_id", None)
    if channel_id:
        channel = bot.get_channel(int(channel_id))
        if channel is not None and getattr(channel, "guild", None) is not None:
            return int(channel.guild.id)
        for candidate in getattr(bot, "guilds", ()):
            channel = candidate.get_channel(int(channel_id))
            if channel is None:
                channel = candidate.get_thread(int(channel_id))
            if channel is not None:
                return int(candidate.id)
    return None


async def _translate_text(guild_id, text, translate, language):
    if not isinstance(text, str) or not text or not guild_id:
        return text
    translated = translate(guild_id, text)
    if translated != text:
        return translated
    target_language = language(guild_id)
    async def fallback():
        from deep_translator import GoogleTranslator
        return await asyncio.to_thread(
            lambda: GoogleTranslator(source="auto", target=target_language).translate(text)
        )
    try:
        result = await asyncio.wait_for(fallback(), timeout=2.0)
        return result if isinstance(result, str) and result.strip() else text
    except Exception:
        return text


async def _localized_embed(embed, guild_id, translate, language):
    if embed is None or not guild_id:
        return embed
    result = embed.copy()
    if result.title:
        result.title = await _translate_text(guild_id, result.title, translate, language)
    if result.description:
        result.description = await _translate_text(guild_id, result.description, translate, language)
    if result.author and result.author.name:
        result.set_author(name=await _translate_text(guild_id, result.author.name, translate, language),
                          url=result.author.url, icon_url=result.author.icon_url)
    if result.footer and result.footer.text:
        result.set_footer(text=await _translate_text(guild_id, result.footer.text, translate, language),
                          icon_url=result.footer.icon_url)
    for index, field in enumerate(result.fields):
        result.set_field_at(index,
            name=await _translate_text(guild_id, field.name, translate, language),
            value=await _translate_text(guild_id, field.value, translate, language),
            inline=field.inline)
    return result


async def _localize_kwargs(kwargs, guild_id, translate, language):
    if not guild_id:
        return kwargs
    content = kwargs.get("content")
    if isinstance(content, str) and content:
        kwargs["content"] = await _translate_text(guild_id, content, translate, language)
    if kwargs.get("embed") is not None:
        kwargs["embed"] = await _localized_embed(kwargs["embed"], guild_id, translate, language)
    if kwargs.get("embeds") is not None:
        kwargs["embeds"] = [await _localized_embed(item, guild_id, translate, language) for item in kwargs["embeds"]]
    return kwargs


def install_discord_localization(bot, translate, language):
    """Translate outgoing guild messages into the selected server language."""
    import discord
    def patch(cls, method_name):
        original = getattr(cls, method_name, None)
        if original is None or getattr(original, "_ironwolf_localized", False):
            return
        @wraps(original)
        async def localized(self, *args, **kwargs):
            guild_id = _guild_id(self, bot)
            args = list(args)
            if args and isinstance(args[0], str):
                args[0] = await _translate_text(guild_id, args[0], translate, language)
            kwargs = await _localize_kwargs(kwargs, guild_id, translate, language)
            return await original(self, *tuple(args), **kwargs)
        localized._ironwolf_localized = True
        setattr(cls, method_name, localized)
    patch(discord.abc.Messageable, "send")
    patch(discord.InteractionResponse, "send_message")
    patch(discord.InteractionResponse, "edit_message")
    patch(discord.Interaction, "edit_original_response")
    patch(discord.Webhook, "send")
