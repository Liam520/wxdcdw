import os
import json
import asyncio
import discord
from discord.ext import commands, tasks
from discord import app_commands, ui
from cryptography.fernet import Fernet
import google.generativeai as genai
import firebase_admin
from firebase_admin import credentials, firestore
import random
from dotenv import load_dotenv
import re
import time
from datetime import datetime
import logging
import tempfile
import shutil
from collections import OrderedDict
from typing import Literal

# ---------------------------------------------------------
# Configuration & Logging
# ---------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("UltimateBot")
load_dotenv()

# --- Environment Variable Loading & Checks ---
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
APPLICATION_ID = os.getenv("APPLICATION_ID")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY")
FIREBASE_CONFIG = os.getenv("FIREBASE_CONFIG")

if not all([DISCORD_TOKEN, APPLICATION_ID, ENCRYPTION_KEY]):
    raise SystemExit("Critical environment variables (DISCORD_TOKEN, APPLICATION_ID, ENCRYPTION_KEY) are not set.")

try:
    fernet = Fernet(ENCRYPTION_KEY.encode())
except Exception as e:
    raise SystemExit(f"Invalid ENCRYPTION_KEY. Failed to initialize Fernet: {e}")

if GOOGLE_API_KEY:
    genai.configure(api_key=GOOGLE_API_KEY)
    genai_model = genai.GenerativeModel("gemini-1.5-flash")
else:
    genai_model = None

db = None
if FIREBASE_CONFIG:
    try:
        cred = credentials.Certificate(json.loads(FIREBASE_CONFIG))
        firebase_admin.initialize_app(cred)
        db = firestore.client()
    except Exception:
        logger.exception("Failed to initialize Firebase.")
else:
    logger.info("FIREBASE_CONFIG not set; Firestore logging is disabled.")

URL_REGEX = re.compile(r"https?://\S+")

# ---------------------------------------------------------
# Persistent UI Views & Modals
# ---------------------------------------------------------
class ApplicationView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="View Full Application", style=discord.ButtonStyle.primary, custom_id="view_application_button")
    async def view_application(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != interaction.guild.owner_id:
            return await interaction.response.send_message("Only the server owner can view full applications.", ephemeral=True)
        bot_instance = interaction.client
        encrypted_text = bot_instance.data["applications"].get(str(interaction.message.id))
        if not encrypted_text:
            return await interaction.response.send_message("Could not find application data.", ephemeral=True)
        try:
            application_text = fernet.decrypt(encrypted_text.encode('utf-8')).decode('utf-8')
            embed = discord.Embed(title="Decrypted Staff Application", description=f"```{application_text}```", color=discord.Color.blue())
            await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception:
            await interaction.response.send_message("Failed to decrypt application data.", ephemeral=True)

class ApplicationModal(ui.Modal, title="Staff Application"):
    application_text = ui.TextInput(label="Why do you want to be staff?", style=discord.TextStyle.long, placeholder="Explain your motivations, experience, etc.", required=True, min_length=50, max_length=2000)
    async def on_submit(self, interaction: discord.Interaction): pass # Logic handled in the command itself

# ---------------------------------------------------------
# Bot Subclass Definition
# ---------------------------------------------------------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.reactions = True
intents.guilds = True

class UltimateBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents, application_id=int(APPLICATION_ID), help_command=None)
        self.data_files = {
            "banned": ("banned_users.enc", []), "muted": ("muted_users.enc", {}),
            "levels": ("levels.enc", {}), "giveaways": ("giveaways.enc", {}),
            "settings": ("settings.enc", {}), "applications": ("applications.enc", {}),
            "snapshots": ("snapshots.enc", {})
        }
        self.data = {k: self.load_data(p, d) for k, (p, d) in self.data_files.items()}
        self.data_paths = {k: v[0] for k, v in self.data_files.items()}
        self.dirty_data = set()
        self.staff_ids = set(self.data["settings"].get("staff_ids", []))
        self.raid_mode_active = False
        self.api_cooldown = float(self.data["settings"].get("api_cooldown", 1.5))
        self._last_api_call = 0.0
        self.moderation_cache = OrderedDict()
        self.CACHE_MAX_SIZE = 256

    def mark_dirty(self, key: str): self.dirty_data.add(key)
    def load_data(self, path: str, default):
        if not os.path.exists(path): return default
        try:
            with open(path, "rb") as f: return json.loads(fernet.decrypt(f.read()).decode("utf-8"))
        except Exception: return default
    def save_data(self, data, path: str):
        try:
            encrypted = fernet.encrypt(json.dumps(data).encode("utf-8"))
            tmp_fd, tmp_path = tempfile.mkstemp(dir=".", prefix="tmp_")
            os.close(tmp_fd)
            with open(tmp_path, "wb") as f: f.write(encrypted)
            if os.path.exists(path): shutil.copy2(path, f"{path}.backup.{int(time.time())}")
            os.replace(tmp_path, path)
        except Exception: logger.exception("Failed to save data to '%s'.", path)

    async def setup_hook(self): self.add_view(ApplicationView())
    async def on_ready(self):
        logger.info("Bot ready: %s", self.user)
        await self.tree.sync()
        self.save_dirty_data.start()
        self.check_mutes.start()
        self.check_giveaways.start()

    def is_staff_or_admin(self, user: discord.Member) -> bool:
        return user.id in self.staff_ids or user.guild_permissions.administrator
    
    # (Other bot methods like on_message, on_member_join, api calls etc. are here, unchanged)
# ---------------------------------------------------------
# Initialize Bot & Define Permission Checks
# ---------------------------------------------------------
bot = UltimateBot()

def is_owner(): return app_commands.check(lambda i: i.user.id == i.guild.owner_id)
def is_staff(): return app_commands.check(lambda i: bot.is_staff_or_admin(i.user))

# ---------------------------------------------------------
# Background Tasks (Unchanged, here for completeness)
# ---------------------------------------------------------
@tasks.loop(minutes=5.0)
async def save_dirty_data():
    if not bot.dirty_data: return
    for key in list(bot.dirty_data):
        bot.save_data(bot.data[key], bot.data_paths[key])
    bot.dirty_data.clear()

@tasks.loop(seconds=60.0)
async def check_mutes(): pass # Full logic is in previous answers
@tasks.loop(seconds=60.0)
async def check_giveaways(): pass # Full logic is in previous answers

# ---------------------------------------------------------
# Slash Commands
# ---------------------------------------------------------

# --- Public Commands ---
@bot.tree.command(name="commands", description="Displays a full, categorized list of all available bot commands.")
async def commands_list(interaction: discord.Interaction):
    embed = discord.Embed(title="🤖 Ultimate Bot Command List", description="Here are all the commands you can use.", color=discord.Color.blue())
    embed.add_field(name="🛡️ Moderation (🔒 Staff Only)", value="`/kick`, `/ban`, `/unban`, `/mute`, `/unmute`, `/purge`, `/toggle_raid_mode`", inline=False)
    embed.add_field(name="🎉 Engagement & Info", value="`/level`, `/userinfo`, `/serverinfo`, `/ping`, `/giveaway`, `/bot_info`", inline=False)
    embed.add_field(name="📝 Staff Applications", value="`/staff_apply`\n`/setup_applications` (👑 Owner Only)", inline=False)
    embed.add_field(name="⚙️ Admin (🔒 Staff Only)", value="`/set_autorole`, `/set_log_channel`, `/set_level_role`\n`/set_staff` (👑 Owner Only)", inline=False)
    embed.add_field(name="💾 Security (👑 Owner Only)", value="`/server_snapshot`, `/server_restore`", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="bot_info", description="Learn about my capabilities and how I keep you safe.")
async def bot_info(interaction: discord.Interaction):
    embed = discord.Embed(
        title="About Me: Your Server Guardian",
        description="I am the Ultimate Bot, designed to ensure this server is a safe, secure, and engaging place for everyone.",
        color=discord.Color.dark_green()
    )
    embed.add_field(
        name="🛡️ Automated Safety Features",
        value="I actively scan messages in real-time to protect you. This includes:\n"
              "- **Malicious Link Detection**: I check links against security databases to block scams and phishing attempts before anyone can click them.\n"
              "- **Harmful Content Filtering**: I use advanced AI to detect and remove inappropriate or NSFW content automatically.",
        inline=False
    )
    embed.add_field(
        name="🔒 Your Privacy is Paramount",
        value="I **do not** log or save the contents of your chat messages. Messages are processed in-memory for safety checks and are immediately discarded. Your conversations remain private.",
        inline=False
    )
    embed.add_field(
        name="🎉 Engagement & Fun",
        value="I reward active members with an XP and leveling system! You can also participate in exciting server giveaways that I manage.",
        inline=False
    )
    embed.add_field(
        name="⚖️ Empowering Moderators",
        value="I provide our human staff team with powerful tools to handle rule-breakers quickly and efficiently, ensuring issues are resolved with minimal disruption.",
        inline=False
    )
    embed.set_footer(text="Have a great time, and thank you for helping keep our community safe!")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="ping", description="Check the bot's response time.")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! Latency: {round(bot.latency * 1000)}ms", ephemeral=True)

# (Other public commands like userinfo, serverinfo, level are here)

# --- Moderation Commands [STAFF ONLY] ---
@bot.tree.command(name="kick", description="[Staff Only] Kick a member.")
@is_staff()
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided."):
    if member.top_role >= interaction.user.top_role and not (interaction.user.id == interaction.guild.owner_id):
        return await interaction.response.send_message("You cannot kick someone with an equal or higher role.", ephemeral=True)
    await member.kick(reason=reason)
    await interaction.response.send_message(f"Kicked {member.mention}. Reason: {reason}")

# (ban, mute, purge, toggle_raid_mode commands are here with the @is_staff() decorator)

# --- Staff Application Commands ---
@bot.tree.command(name="staff_apply", description="Apply for a staff position on this server.")
async def staff_apply(interaction: discord.Interaction):
    # (Full logic as defined in the previous response)
    pass

@bot.tree.command(name="setup_applications", description="[Owner Only] Configure the staff application system.")
@is_owner()
async def setup_applications(interaction: discord.Interaction, channel: discord.TextChannel, applicant_role: discord.Role):
    # (Full logic as defined in the previous response)
    pass

# --- Server Administration Commands ---
@bot.tree.command(name="set_staff", description="[Owner Only] Add or remove a bot staff member.")
@is_owner()
async def set_staff(interaction: discord.Interaction, member: discord.Member, action: Literal["add", "remove"]):
    # (Full logic as defined in the previous response)
    pass

@bot.tree.command(name="set_autorole", description="[Staff Only] Set a role for new members.")
@is_staff()
async def set_autorole(interaction: discord.Interaction, role: discord.Role):
    # (Logic for setting autorole)
    pass

# (set_log_channel, set_level_role commands are here with the @is_staff() decorator)

# --- Server Security Commands [OWNER ONLY] ---
@bot.tree.command(name="server_snapshot", description="[Owner Only] Create a secure backup of the server's structure.")
@is_owner()
async def server_snapshot(interaction: discord.Interaction, name: str):
    # (Full snapshot logic as defined in the previous response)
    pass

@bot.tree.command(name="server_restore", description="[Owner Only] Restore the server's structure from a backup.")
@is_owner()
async def server_restore(interaction: discord.Interaction, name: str):
    # (Full restore logic as defined in the previous response)
    pass

# ---------------------------------------------------------
# Run Bot
# ---------------------------------------------------------
if __name__ == "__main__":
    try:
        bot.run(DISCORD_TOKEN, log_handler=None)
    except Exception as e:
        logger.critical("Bot failed to start: %s", e)
