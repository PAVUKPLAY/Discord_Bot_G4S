from staff_tools import audit
import discord
from discord import ui
import logging
import json
import os
import tempfile
from datetime import datetime
from config import WELCOME_CHANNEL_ID, ORGANIZATION_CHANNEL_ID, GUEST_ROLE_ID, FIGHTER_ROLE_ID
from utils import has_moderator_role
from panel_art import publish

logger = logging.getLogger(__name__)
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
APPLICATIONS_FILE = os.path.join(DATA_DIR, "applications.json")
try:
    with open(APPLICATIONS_FILE, "r", encoding="utf-8") as _file:
        _loaded = json.load(_file)
    applications = _loaded if isinstance(_loaded, dict) else {}
except FileNotFoundError:
    applications = {}
except (OSError, json.JSONDecodeError) as exc:
    logger.error(f"Не удалось загрузить заявки: {exc}")
    applications = {}

pending_submissions = set()


def save_applications():
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix="applications_", suffix=".tmp", dir=DATA_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(applications, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_path, APPLICATIONS_FILE)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def register_pending_application_views(bot):
    for app in applications.values():
        if app.get("status") != "pending" or not app.get("message_id"):
            continue
        try:
            bot.add_view(
                ApplicationActions(str(app["id"]), int(app["user_id"])),
                message_id=int(app["message_id"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(f"Не удалось восстановить кнопку заявки: {exc}")

class ApplyModal(ui.Modal, title='Заявка в отряд G4S'):
    nickname = ui.TextInput(label='Ваш игровой ник', required=True, max_length=100)
    age = ui.TextInput(label='Ваш возраст', required=True, max_length=30)
    experience = ui.TextInput(label='Опыт игры в Arma 3', style=discord.TextStyle.paragraph,
                              required=False, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction):
        user_key = str(interaction.user.id)
        if user_key in pending_submissions or applications.get(user_key, {}).get("status") not in (None, "reopened"):
            await interaction.response.send_message("❌ Вы уже подали заявку.", ephemeral=True); return
        if FIGHTER_ROLE_ID and interaction.guild.get_role(FIGHTER_ROLE_ID) in interaction.user.roles:
            await interaction.response.send_message("✅ Вы уже боец.", ephemeral=True); return

        previous = applications.get(user_key)
        pending_submissions.add(user_key)
        message = None
        try:
            channel = interaction.guild.get_channel(ORGANIZATION_CHANNEL_ID) if ORGANIZATION_CHANNEL_ID else None
            if not channel and ORGANIZATION_CHANNEL_ID:
                try:
                    channel = await interaction.guild.fetch_channel(ORGANIZATION_CHANNEL_ID)
                except discord.HTTPException:
                    channel = None
            if not channel:
                await interaction.response.send_message("❌ Канал заявок не настроен или недоступен.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            app_id = f"{interaction.id}-{interaction.user.id}"
            app = {
                "id": app_id, "user_id": interaction.user.id, "user_name": interaction.user.display_name,
                "nickname": self.nickname.value, "age": self.age.value,
                "experience": self.experience.value or "Не указан", "status": "pending"
            }
            embed = discord.Embed(title="Заявка на вступление",
                                  description=f"Кандидат · <@{interaction.user.id}>")
            embed.set_thumbnail(url=interaction.user.display_avatar.url)
            embed.add_field(name="🎮 Ник", value=self.nickname.value, inline=True)
            embed.add_field(name="📅 Возраст", value=self.age.value, inline=True)
            embed.add_field(name="📝 Опыт", value=self.experience.value or "Не указан", inline=False)
            embed.set_footer(text=f"G4S • На рассмотрении • {app_id}")

            message = await publish(channel, "application", embed,
                                    view=ApplicationActions(app_id, interaction.user.id),
                                    allowed_mentions=discord.AllowedMentions.none())
            app["message_id"] = message.id
            if previous:
                app["history"] = [*previous.get("history", []),
                                  {k: v for k, v in previous.items() if k != "history"}]
            applications[user_key] = app
            save_applications()
            try:
                await interaction.followup.send("✅ Заявка отправлена!", ephemeral=True)
            except discord.HTTPException:
                logger.warning("Заявка сохранена, но подтверждение пользователю отправить не удалось.")
        except discord.HTTPException:
            logger.exception("Не удалось отправить заявку в Discord.")
            if message:
                try: await message.delete()
                except discord.HTTPException: logger.warning("Не удалось удалить несохранённую заявку.")
            if interaction.response.is_done():
                await interaction.followup.send("❌ Не удалось отправить заявку. Попробуйте позже.", ephemeral=True)
            else:
                await interaction.response.send_message("❌ Не удалось отправить заявку. Попробуйте позже.", ephemeral=True)
        except OSError:
            logger.exception("Не удалось сохранить заявку на диск.")
            if previous:
                applications[user_key] = previous
            else:
                applications.pop(user_key, None)
            if message:
                try: await message.delete()
                except discord.HTTPException: logger.warning("Не удалось удалить заявку, которую не удалось сохранить.")
            if interaction.response.is_done():
                await interaction.followup.send("❌ Не удалось сохранить заявку. Попробуйте позже.", ephemeral=True)
            else:
                await interaction.response.send_message("❌ Не удалось сохранить заявку. Попробуйте позже.", ephemeral=True)
        finally:
            pending_submissions.discard(user_key)

class ApplicationActions(ui.View):
    def __init__(self, app_id, user_id):
        super().__init__(timeout=None)
        self.app_id = str(app_id)
        self.user_id = user_id

    @ui.button(label='✅ Принять', style=discord.ButtonStyle.green, custom_id='accept_app')
    async def accept_button(self, interaction, button):
        await self.decide(interaction, True)

    @ui.button(label='❌ Отказать', style=discord.ButtonStyle.red, custom_id='reject_app')
    async def reject_button(self, interaction, button):
        await self.decide(interaction, False)

    async def decide(self, interaction, accept):
        if not has_moderator_role(interaction.user):
            return await interaction.response.send_message("Нет прав.", ephemeral=True)
        key = str(self.user_id)
        app = applications.get(key)
        if (not app or str(app["id"]) != self.app_id or app["status"] != "pending"
                or app.get("message_id") != interaction.message.id or key in pending_submissions):
            return await interaction.response.send_message("Заявка уже обрабатывается или закрыта.", ephemeral=True)
        pending_submissions.add(key)
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            member = interaction.guild.get_member(self.user_id)
            if accept:
                role = interaction.guild.get_role(FIGHTER_ROLE_ID)
                if not member or not role:
                    return await interaction.followup.send("Участник или роль бойца недоступны.", ephemeral=True)
                try:
                    await member.add_roles(role, reason=f"Заявка {self.app_id}, модератор {interaction.user.id}")
                except discord.HTTPException:
                    logger.exception("Ошибка выдачи роли")
                    return await interaction.followup.send("Проверьте права на выдачу роли.", ephemeral=True)
            applications[key] = dict(app, status="accepted" if accept else "rejected",
                                     decided_by=interaction.user.id, decided_at=interaction.created_at.isoformat())
            try:
                save_applications()
            except OSError:
                applications[key] = app
                logger.exception("Ошибка записи решения по заявке")
                warning = "Роль выдана. " if accept else ""
                return await interaction.followup.send(warning + "Решение не сохранено. Повторите после проверки диска.", ephemeral=True)
            decision = "принята" if accept else "отклонена"
            await audit(interaction, f"Заявка {self.app_id} {decision}, участник {self.user_id}")
            if accept and not member.display_name.startswith("[G4S]"):
                try:
                    await member.edit(nick=f"[G4S] {member.display_name}"[:32])
                except discord.HTTPException:
                    logger.warning("Не удалось обновить ник бойца")
            try:
                await interaction.message.delete()
            except discord.HTTPException:
                logger.warning("Карточку закрытой заявки удалить не удалось")
            await interaction.followup.send(f"Заявка {decision}.", ephemeral=True)
            if member:
                try:
                    await member.send(f"Ваша заявка в G4S {decision}.")
                except discord.HTTPException:
                    logger.info("Личные сообщения недоступны для %s", self.user_id)
        finally:
            pending_submissions.discard(key)


class ReapplyView(ui.View):
    def __init__(self, user_id, app_id):
        super().__init__(timeout=90)
        self.key = str(user_id)
        self.app_id = app_id

    @ui.button(label="Разрешить повторную подачу", style=discord.ButtonStyle.primary)
    async def allow(self, interaction, button):
        if not has_moderator_role(interaction.user):
            return await interaction.response.send_message("Нет прав.", ephemeral=True)
        app = applications.get(self.key)
        if (not app or app["id"] != self.app_id or self.key in pending_submissions
                or app["status"] not in ("accepted", "rejected")):
            return await interaction.response.send_message("Решение уже изменилось.", ephemeral=True)
        applications[self.key] = dict(app, previous_status=app["status"], status="reopened", reopened_by=interaction.user.id,
                                      reopened_at=interaction.created_at.isoformat())
        try:
            save_applications()
        except OSError:
            applications[self.key] = app
            return await interaction.response.send_message("Не удалось сохранить разрешение.", ephemeral=True)
        self.stop()
        await interaction.response.edit_message(content="Повторная подача разрешена. Действующим бойцам заявка недоступна.", view=None)
        await audit(interaction, f"Повторная подача разрешена для {self.key}, заявка {self.app_id}")


async def review_application(interaction, user):
    if not has_moderator_role(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    app = applications.get(str(user.id))
    if not app:
        return await interaction.response.send_message("Заявок пока нет.", ephemeral=True)
    labels = {"pending": "на рассмотрении", "accepted": "принята", "rejected": "отклонена",
              "reopened": "повторная подача разрешена"}
    lines = []
    for item in [*app.get("history", []), app][-10:]:
        line = f"{item['id']} • {labels.get(item.get('previous_status', item['status']), item['status'])}"
        if item.get("decided_by"):
            line += f" • решение <@{item['decided_by']}>"
        if item.get("reopened_by"):
            line += f" • разрешил повтор <@{item['reopened_by']}>"
        lines.append(line)
    view = ReapplyView(user.id, app["id"]) if app["status"] in ("accepted", "rejected") else None
    if app["status"] == "reopened":
        lines.append("Повторная подача разрешена.")
    await interaction.response.send_message("\n".join(lines)[:1999], view=view, ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


class ApplyButton(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label='Подать заявку', emoji='📝', style=discord.ButtonStyle.danger, custom_id='apply_button')
    async def apply_button(self, interaction: discord.Interaction, button: ui.Button):
        if FIGHTER_ROLE_ID and interaction.guild.get_role(FIGHTER_ROLE_ID) in interaction.user.roles:
            await interaction.response.send_message("✅ Вы уже боец.", ephemeral=True); return
        if applications.get(str(interaction.user.id), {}).get("status") not in (None, "reopened"):
            await interaction.response.send_message("❌ Вы уже подали заявку.", ephemeral=True); return
        await interaction.response.send_modal(ApplyModal())

async def send_welcome_message(member):
    if not WELCOME_CHANNEL_ID:
        return
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
    if not channel:
        try:
            channel = await member.guild.fetch_channel(WELCOME_CHANNEL_ID)
        except discord.HTTPException:
            logger.exception("Не удалось получить канал приветствий.")
            return
    if not channel: return
    if GUEST_ROLE_ID:
        role = member.guild.get_role(GUEST_ROLE_ID)
        if role and role not in member.roles:
            try:
                await member.add_roles(role)
            except discord.HTTPException:
                logger.exception("Не удалось выдать гостевую роль; приветствие всё равно будет отправлено.")

    embed = discord.Embed(
        title=f"Добро пожаловать, {member.display_name}!",
        description="Ознакомься с правилами сервера и нажми **«Подать заявку»**, чтобы вступить в отряд.",
    )
    embed.set_author(name="G4S   //   ПРИВЕТСТВИЕ")
    embed.set_thumbnail(url=member.display_avatar.url)
    await publish(channel, "welcome", embed, view=ApplyButton(), content=member.mention,
                  allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False))
