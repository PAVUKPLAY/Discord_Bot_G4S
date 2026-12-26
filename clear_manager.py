import logging
from staff_tools import audit
from datetime import timedelta
from typing import Literal

import discord
from discord import app_commands

logger = logging.getLogger(__name__)
clear = app_commands.Group(
    name="clear", description="Удалить сообщения в текущем канале",
    guild_only=True,
    default_permissions=discord.Permissions(manage_messages=True),
)
active_channels = set()


def can_clear(interaction):
    channel = interaction.channel
    return (
        isinstance(channel, (discord.TextChannel, discord.Thread))
        and interaction.permissions.manage_messages
        and interaction.app_permissions.manage_messages
        and interaction.app_permissions.read_message_history
    )


class ConfirmClear(discord.ui.View):
    def __init__(self, interaction, *, limit=None, after=None, author_id=None):
        super().__init__(timeout=60)
        self.owner_id = interaction.user.id
        self.scope = "Очистка"
        self.before = discord.Object(id=interaction.id)
        self.limit = limit
        self.after = after
        self.author_id = author_id

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("Подтверждение доступно автору команды.", ephemeral=True)
        return False

    @discord.ui.button(label="Удалить сообщения", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        channel = interaction.channel
        if not can_clear(interaction):
            await interaction.response.edit_message(content="Для очистки здесь нужны права управления сообщениями и доступ бота к истории.", view=None)
            self.stop()
            return
        if channel.id in active_channels:
            await interaction.response.send_message("В этом канале уже идёт очистка.", ephemeral=True)
            return
        active_channels.add(channel.id)
        self.stop()
        deleted = 0
        try:
            await interaction.response.edit_message(content="Удаляю выбранные сообщения…", view=None)
            # Discord accepts at most 100 messages per bulk delete.
            # Older messages have to be deleted individually.
            before = self.before
            remaining = self.limit
            while remaining != 0:
                size = min(100, remaining) if remaining is not None else 100
                page = [message async for message in channel.history(
                    limit=size, before=before, after=self.after, oldest_first=False
                )]
                if not page:
                    break
                before = page[-1]
                if remaining is not None:
                    remaining -= len(page)
                cutoff = discord.utils.utcnow() - timedelta(days=14) + timedelta(seconds=30)
                batch = []
                for message in page:
                    if self.author_id is not None and message.author.id != self.author_id:
                        continue
                    if message.created_at > cutoff:
                        batch.append(message)
                    else:
                        try:
                            await message.delete()
                        except discord.NotFound:
                            continue
                        deleted += 1
                if batch:
                    if len(batch) == 1:
                        try:
                            await batch[0].delete()
                        except discord.NotFound:
                            continue
                    else:
                        await channel.delete_messages(batch)
                    deleted += len(batch)
            result = f"Удалено сообщений: **{deleted}**."
        except discord.HTTPException:
            logger.exception("Ошибка /clear в канале %s, удалено %s", channel.id, deleted)
            result = f"Очистка прервана. Удалено сообщений: **{deleted}**."
        finally:
            active_channels.discard(channel.id)
        await audit(interaction, f"/clear {self.scope} • {result}")
        if not interaction.is_expired():
            await interaction.edit_original_response(content=result)
        else:
            logger.info("/clear в канале %s: %s", channel.id, result)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="Очистка отменена.", view=None)


async def prompt(interaction, scope, **filters):
    if not can_clear(interaction):
        await interaction.response.send_message(
            "Команда доступна в текстовых каналах и ветках. Вам нужны права управления сообщениями, а боту — эти же права и доступ к истории.",
            ephemeral=True,
        )
        return
    view = ConfirmClear(interaction, **filters)
    view.scope = scope
    if view.author_id:
        view.scope = f"Автор ID {view.author_id}, с {view.after or 'начала истории'}"
    await interaction.response.send_message(
        f"**{scope}**\nКанал: {interaction.channel.mention}. Закреплённые сообщения тоже попадут под очистку.\nПодтвердите удаление в течение минуты.",
        view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
    )


@clear.command(name="recent", description="Удалить заданное число последних сообщений")
@app_commands.describe(count="Количество сообщений")
async def recent(interaction: discord.Interaction, count: app_commands.Range[int, 1, 1000]):
    await prompt(interaction, f"Последние сообщения ({count})", limit=count)


@clear.command(name="time", description="Удалить сообщения за выбранный период")
@app_commands.describe(amount="Длительность периода", unit="Единица времени")
async def period(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 365],
                 unit: Literal["Минуты", "Часы", "Дни"]):
    parameter = {"Минуты": "minutes", "Часы": "hours", "Дни": "days"}[unit]
    after = interaction.created_at - timedelta(**{parameter: amount})
    await prompt(interaction, f"Сообщения за период ({amount}, {unit.lower()})", after=after)


@clear.command(name="all", description="Удалить всю историю текущего канала")
async def all_messages(interaction: discord.Interaction):
    await prompt(interaction, "Вся история канала")


@clear.command(name="user", description="Удалить сообщения выбранного пользователя в этом канале")
@app_commands.describe(user="Автор сообщений", days="За сколько последних дней искать. По умолчанию вся история")
async def user_messages(interaction: discord.Interaction, user: discord.User,
                        days: app_commands.Range[int, 1, 365] | None = None):
    after = interaction.created_at - timedelta(days=days) if days is not None else None
    scope = f"Сообщения {discord.utils.escape_markdown(user.display_name)}"
    if days is not None:
        scope += f" за период в {days} дн."
    await prompt(interaction, scope, after=after, author_id=user.id)
