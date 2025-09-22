# bot.py
import os
import json
import asyncio
import discord
from discord.ext import commands, tasks
from discord import app_commands
from cryptography.fernet import Fernet
import google.generativeai as genai
import firebase_admin
from firebase_admin import credentials, firestore
import random
from dotenv import load_dotenv
import re
import time
from datetime import datetime, timedelta
import logging
import tempfile
import shutil

# ---------------------------------------------------------
# Configuration & Logging
# ---------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("UltimateBot")

load_dotenv()

# Required environment variables
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
APPLICATION_ID = os.getenv("APPLICATION_ID")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
FIREBASE_CONFIG = os.getenv("FIREBASE_CONFIG")
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY")

if not ENCRYPTION_KEY:
    logger.error("ENCRYPTION_KEY is not set in environment variables. Exiting.")
    raise SystemExit(1)
fernet = Fernet(ENCRYPTION_KEY.encode())

if not DISCORD_TOKEN:
    logger.error("DISCORD_TOKEN not set. Exiting.")
    raise SystemExit(1)

if GOOGLE_API_KEY:
    genai.configure(api_key=GOOGLE_API_KEY)
    genai_model = genai.GenerativeModel("gemini-2.5-flash-preview-05-20")
else:
    genai_model = None
    logger.warning("GOOGLE_API_KEY not set: Gemini-based features will be disabled.")

# Initialize Firebase Admin SDK if config provided
db = None
if FIREBASE_CONFIG:
    try:
        cred = credentials.Certificate(json.loads(FIREBASE_CONFIG))
        firebase_admin.initialize_app(cred)
        db = firestore.client()
        logger.info("Initialized Firebase Admin SDK.")
    except Exception as e:
        logger.exception("Failed to initialize Firebase Admin SDK: %s", e)
        db = None
else:
    logger.info("FIREBASE_CONFIG not provided; Firestore logging will be disabled.")

# ---------------------------------------------------------
# Bot subclass
# ---------------------------------------------------------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.reactions = True
intents.guilds = True

URL_REGEX = re.compile(r"https?://\S+")

class UltimateBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="!",
            intents=intents,
            application_id=int(APPLICATION_ID) if APPLICATION_ID else None,
            help_command=None
        )

        # Data file map (path, default_value)
        self.data_files = {
            "banned": ("banned_users.enc", []),
            "muted": ("muted_users.enc", {}),
            "levels": ("levels.enc", {}),
            "giveaways": ("giveaways.enc", {}),
            "settings": ("settings.enc", {})
        }
        # Load all data
        self.data = {}
        for key, (path, default) in self.data_files.items():
            self.data[key] = self.load_data(path, default)

        # Cache and runtime state
        self.data_paths = {k: v[0] for k, v in self.data_files.items()}
        self.staff_ids = set(self.data["settings"].get("staff_ids", []))
        self.cooldowns = {}
        self.raid_mode_active = False
        self.allow_nsfw_owner = False
        self.nsfw_toggle_task = None
        self.api_cooldown = float(self.data["settings"].get("api_cooldown", 1.0))
        self._last_api_call = 0.0

        # periodic tasks will be started in on_ready()

    # -------------------
    # File encryption helpers
    # -------------------
    def load_data(self, path, default):
        if not os.path.exists(path):
            logger.info("Data file %s not found; initializing default.", path)
            return default
        try:
            with open(path, "rb") as f:
                encrypted = f.read()
            decrypted = fernet.decrypt(encrypted)
            return json.loads(decrypted.decode())
        except Exception as e:
            logger.exception("Failed to load or decrypt %s: %s", path, e)
            # create backup of the corrupted file
            try:
                backup_path = f"{path}.corrupt.{int(time.time())}"
                shutil.copy2(path, backup_path)
                logger.info("Saved corrupted backup to %s", backup_path)
            except Exception:
                logger.exception("Unable to create corrupt backup for %s", path)
            return default

    def save_data(self, data, path):
        """Atomically write encrypted JSON to path. Create backup of previous file."""
        tmp_fd, tmp_path = tempfile.mkstemp(dir=".", prefix="tmp_")
        os.close(tmp_fd)
        try:
            # encrypt serialized data
            plaintext = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
            encrypted = fernet.encrypt(plaintext)

            # write to temp file
            with open(tmp_path, "wb") as f:
                f.write(encrypted)

            # backup existing file if exists
            if os.path.exists(path):
                backup_path = f"{path}.backup.{int(time.time())}"
                try:
                    shutil.copy2(path, backup_path)
                    logger.info("Created backup of %s at %s", path, backup_path)
                except Exception:
                    logger.exception("Failed to create backup for %s", path)

            # atomic replace
            os.replace(tmp_path, path)
            logger.debug("Saved encrypted data to %s", path)
        except Exception as e:
            logger.exception("Failed to save data to %s: %s", path, e)
            # cleanup tmp
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except:
                pass

    def persist_all(self):
        for key, (path, default) in self.data_files.items():
            self.save_data(self.data[key], path)

    # -------------------
    # Lifecycle events
    # -------------------
    async def setup_hook(self):
        # register persistent views or cogs here if you break them into cogs later
        pass

    async def on_ready(self):
        logger.info("Bot ready: %s (%s)", self.user, self.user.id)
        try:
            synced = await self.tree.sync()
            logger.info("Synced %s app commands", len(synced))
        except Exception as e:
            logger.exception("Error syncing app commands: %s", e)

        # START THE TASKS HERE, AFTER THE BOT IS READY
        if not self.check_mutes.is_running():
            self.check_mutes.start()
        if not self.check_giveaways.is_running():
            self.check_giveaways.start()

        await self.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name="/help"))

    # -------------------
    # Utilities
    # -------------------
    def is_owner_member(self, member: discord.Member) -> bool:
        return member.id == getattr(member.guild, "owner_id", None)

    def is_staff_or_admin_member(self, member: discord.Member) -> bool:
        return member.id in self.staff_ids or member.guild_permissions.administrator

    async def rate_limit_api(self):
        now = time.time()
        elapsed = now - self._last_api_call
        if elapsed < self.api_cooldown:
            await asyncio.sleep(self.api_cooldown - elapsed)
        self._last_api_call = time.time()

    async def log_admin_action(self, action_type: str, user: discord.abc.User, reason: str, admin: discord.abc.User):
        """Log admin action to Firestore if available (sync)."""
        logger.info("Admin action: %s by %s on %s (%s)", action_type, admin, user, reason)
        if db is None:
            logger.debug("Firestore disabled; skipping log write.")
            return
        try:
            doc_ref = db.collection("admin_logs").document()
            # Firestore SDK is synchronous; call normally.
            doc_ref.set({
                "action_type": action_type,
                "user_id": int(user.id) if hasattr(user, "id") else None,
                "user_name": str(user),
                "admin_id": int(admin.id) if hasattr(admin, "id") else None,
                "admin_name": str(admin),
                "reason": reason,
                "timestamp": firestore.SERVER_TIMESTAMP
            })
            logger.debug("Wrote admin log to Firestore.")
        except Exception as e:
            logger.exception("Failed to write admin action to Firestore: %s", e)

    # -------------------
    # Content safety via Gemini (optional)
    # -------------------
    async def check_link_threat(self, url: str) -> bool:
        if genai_model is None:
            logger.debug("Gemini disabled; assuming links are safe.")
            return False
        await self.rate_limit_api()
        prompt = (
            f"Use Google Search to analyze the following URL for security threats, phishing, or malware. "
            f"Respond with exactly 'THREAT' if you find any indication of a threat, otherwise respond with 'SAFE'. "
            f"Do not provide any additional text. URL: {url}"
        )
        try:
            response = await asyncio.to_thread(
                genai_model.generate_content,
                prompt,
                tools=[{"google_search": {}}]
            )
            text = getattr(response, "text", "") or str(response)
            return "THREAT" in text.strip().upper()
        except Exception as e:
            logger.exception("Gemini link-check failed: %s", e)
            return False

    async def check_for_harmful_content(self, message_content: str) -> bool:
        if genai_model is None:
            logger.debug("Gemini disabled; not marking content as harmful.")
            return False
        await self.rate_limit_api()
        prompt = (
            "Review the following text for content that is harmful to children or is sexually explicit (NSFW). "
            "If appropriate, respond with exactly 'SAFE'. If inappropriate, respond with exactly 'UNSAFE'. "
            "Do not provide additional explanation.\n\n"
            f"Text: {message_content}"
        )
        try:
            response = await asyncio.to_thread(genai_model.generate_content, prompt)
            text = getattr(response, "text", "") or str(response)
            return "UNSAFE" in text.strip().upper()
        except Exception as e:
            logger.exception("Gemini moderation check failed: %s", e)
            return False

    # -------------------
    # Event handlers
    # -------------------
    async def on_message(self, message: discord.Message):
        # Ignore bots and DMs (you can allow DMs later if desired)
        if message.author.bot or not message.guild:
            return

        # If raid override active, skip moderation/leveling
        if self.raid_mode_active:
            return

        # Levels system (simple)
        user_id = str(message.author.id)
        if user_id not in self.data["levels"]:
            self.data["levels"][user_id] = {"xp": 0, "level": 0, "last_message": 0}

        now = time.time()
        last_msg = self.data["levels"][user_id].get("last_message", 0)
        if now - last_msg > 60:
            self.data["levels"][user_id]["xp"] += random.randint(1, 3)
            self.data["levels"][user_id]["last_message"] = now
            # leveling formula
            lvl = self.data["levels"][user_id]["level"]
            xp_needed = 5 * (lvl ** 2) + 50
            if self.data["levels"][user_id]["xp"] >= xp_needed:
                self.data["levels"][user_id]["level"] += 1
                try:
                    await message.channel.send(f"{message.author.mention} leveled up to level {self.data['levels'][user_id]['level']}!")
                except Exception:
                    logger.debug("Couldn't announce level in channel (permissions?)")
                # check for role rewards
                await self.check_level_roles(message.author, self.data["levels"][user_id]["level"])
            # persist levels
            self.save_data(self.data["levels"], self.data_paths["levels"])

        # Owner NSFW override
        if self.is_owner_member(message.author) and self.allow_nsfw_owner:
            return

        # Check for links
        urls = URL_REGEX.findall(message.content or "")
        if urls:
            for url in urls:
                try:
                    is_threat = await self.check_link_threat(url)
                except Exception:
                    is_threat = False
                if is_threat:
                    try:
                        await message.channel.send(f"⚠️ {message.author.mention}, that link appears to be a threat: `{url}`")
                    except Exception:
                        pass
                    await self.log_admin_action("potential_threat_link", message.author, f"Posted flagged link: {url}", self.user)

        # Check for harmful content
        try:
            harmful = await self.check_for_harmful_content(message.content)
        except Exception:
            harmful = False
        if harmful:
            try:
                await message.delete()
            except Exception:
                logger.debug("Could not delete message flagged as harmful.")
            try:
                await message.author.send(
                    f"Your message in {message.guild.name} was removed because it was flagged as potentially harmful or explicit. Please review the server rules."
                )
            except Exception:
                logger.debug("Could not DM user about removed message.")

    async def on_member_join(self, member: discord.Member):
        settings = self.data["settings"]
        if "autorole" in settings:
            role = member.guild.get_role(int(settings["autorole"]))
            if role:
                try:
                    await member.add_roles(role, reason="Autorole on join")
                except Exception:
                    logger.exception("Failed to add autorole to %s", member)
        if "log_channel" in settings:
            channel = self.get_channel(int(settings["log_channel"]))
            if channel:
                embed = discord.Embed(
                    title="Member Joined",
                    description=f"{member.mention} (ID: {member.id})",
                    color=discord.Color.green(),
                    timestamp=datetime.utcnow()
                )
                avatar_url = member.avatar.url if getattr(member, "avatar", None) else member.default_avatar.url
                embed.set_thumbnail(url=avatar_url)
                embed.add_field(name="Account Created", value=member.created_at.strftime("%Y-%m-%d %H:%M:%S"), inline=False)
                try:
                    await channel.send(embed=embed)
                except Exception:
                    logger.exception("Failed to send join log to %s", channel)

    # -------------------
    # Periodic tasks
    # -------------------
    @tasks.loop(seconds=60.0)
    async def check_mutes(self):
        now = time.time()
        to_unmute = []
        for user_id, mute_data in list(self.data["muted"].items()):
            try:
                if mute_data["end_time"] <= now:
                    to_unmute.append(user_id)
            except Exception:
                # if data corrupt, remove it
                logger.debug("Invalid mute entry for %s, removing", user_id)
                to_unmute.append(user_id)

        for user_id in to_unmute:
            mute_entry = self.data["muted"].get(user_id)
            if not mute_entry:
                continue
            guild = self.get_guild(mute_entry["guild_id"])
            if not guild:
                del self.data["muted"][user_id]
                self.save_data(self.data["muted"], self.data_paths["muted"])
                continue
            member = guild.get_member(int(user_id))
            if not member:
                del self.data["muted"][user_id]
                self.save_data(self.data["muted"], self.data_paths["muted"])
                continue
            try:
                mute_role = discord.utils.get(guild.roles, name="Muted")
                if mute_role and mute_role in member.roles:
                    await member.remove_roles(mute_role, reason="Mute expired")
                del self.data["muted"][user_id]
                self.save_data(self.data["muted"], self.data_paths["muted"])
                try:
                    await member.send(f"Your mute in {guild.name} has expired.")
                except Exception:
                    pass
                logger.info("Unmuted %s in %s", member, guild)
            except discord.Forbidden:
                logger.warning("Missing permissions to unmute %s in %s", member, guild)

    @tasks.loop(seconds=60.0)
    async def check_giveaways(self):
        now = int(time.time())
        ended = [mid for mid, gd in list(self.data["giveaways"].items()) if gd.get("end_time", 0) <= now]
        for msg_id in ended:
            gd = self.data["giveaways"].get(msg_id)
            if not gd:
                continue
            guild = self.get_guild(gd["guild_id"])
            channel = guild.get_channel(gd["channel_id"]) if guild else None
            if not guild or not channel:
                logger.debug("Giveaway channel/guild not found, removing giveaway %s", msg_id)
                del self.data["giveaways"][msg_id]
                self.save_data(self.data["giveaways"], self.data_paths["giveaways"])
                continue
            try:
                message = await channel.fetch_message(int(msg_id))
                participants = []
                for reaction in message.reactions:
                    if str(reaction.emoji) == "🎉":
                        async for user in reaction.users():
                            if not user.bot:
                                participants.append(user)
                        break
                if not participants:
                    await channel.send(f"The giveaway for **{gd.get('prize','prize')}** ended with no participants.")
                else:
                    winner = random.choice(participants)
                    await channel.send(f"🎉 Congratulations {winner.mention}! You won the giveaway: **{gd.get('prize','prize')}**")
                    try:
                        await winner.send(f"Congrats! You won **{gd.get('prize','prize')}** in **{guild.name}**.")
                    except Exception:
                        pass
            except discord.NotFound:
                logger.warning("Giveaway message %s not found in channel %s", msg_id, channel)
            except Exception as e:
                logger.exception("Error ending giveaway %s: %s", msg_id, e)

            # remove giveaway data
            if msg_id in self.data["giveaways"]:
                del self.data["giveaways"][msg_id]
                self.save_data(self.data["giveaways"], self.data_paths["giveaways"])

    # -------------------
    # Helpers for level roles
    # -------------------
    async def check_level_roles(self, member: discord.Member, level: int):
        settings = self.data["settings"]
        level_roles = settings.get("level_roles", {})
        # level_roles keys stored as strings
        for required_str, role_id in level_roles.items():
            try:
                required = int(required_str)
            except Exception:
                continue
            if level >= required:
                role = member.guild.get_role(int(role_id))
                if role and role not in member.roles:
                    try:
                        await member.add_roles(role)
                        try:
                            await member.send(f"Congrats! You earned the {role.name} role for reaching level {level}.")
                        except Exception:
                            pass
                    except Exception:
                        logger.exception("Failed to add level role %s to %s", role, member)

# ---------------------------------------------------------
# App command checks that use the bot instance
# ---------------------------------------------------------
def check_is_owner():
    async def predicate(interaction: app_commands.Context | discord.Interaction):
        return interaction.user.id == interaction.guild.owner_id
    return app_commands.check(predicate)

def check_is_staff_or_admin():
    async def predicate(interaction: app_commands.Context | discord.Interaction):
        bot = interaction.client
        return interaction.user.id in getattr(bot, "staff_ids", set()) or interaction.user.guild_permissions.administrator
    return app_commands.check(predicate)

# ---------------------------------------------------------
# Register slash commands (using decorators)
# ---------------------------------------------------------
bot = UltimateBot()

# -- MODERATION --
@bot.tree.command(name="kick", description="Kick a member from the server")
@app_commands.describe(member="The member to kick", reason="Reason")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided."):
    if member.id == interaction.user.id:
        await interaction.response.send_message("You cannot kick yourself.", ephemeral=True)
        return
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message("You cannot kick someone with a higher or equal role.", ephemeral=True)
        return
    try:
        await member.kick(reason=reason)
        embed = discord.Embed(title="Member Kicked", description=f"{member} was kicked.", color=discord.Color.red())
        embed.add_field(name="Moderator", value=interaction.user.mention)
        embed.add_field(name="Reason", value=reason, inline=False)
        await interaction.response.send_message(embed=embed)
        await bot.log_admin_action("kick", member, reason, interaction.user)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to kick that member.", ephemeral=True)

@bot.tree.command(name="ban", description="Ban a member from the server")
@app_commands.describe(member="Member to ban", reason="Reason")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided."):
    if member.id == interaction.user.id:
        await interaction.response.send_message("You cannot ban yourself.", ephemeral=True)
        return
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message("You cannot ban someone with a higher or equal role.", ephemeral=True)
        return
    try:
        await member.ban(reason=reason)
        # persist to banned list
        if member.id not in bot.data["banned"]:
            bot.data["banned"].append(member.id)
            bot.save_data(bot.data["banned"], bot.data_paths["banned"])
        embed = discord.Embed(title="Member Banned", description=f"{member} was banned.", color=discord.Color.red())
        embed.add_field(name="Moderator", value=interaction.user.mention)
        embed.add_field(name="Reason", value=reason, inline=False)
        await interaction.response.send_message(embed=embed)
        await bot.log_admin_action("ban", member, reason, interaction.user)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to ban that member.", ephemeral=True)

@bot.tree.command(name="unban", description="Unban a user by ID")
@app_commands.describe(user_id="Numeric user ID")
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str):
    try:
        uid = int(user_id)
    except ValueError:
        await interaction.response.send_message("Please supply a valid numeric user ID.", ephemeral=True)
        return
    try:
        user = await bot.fetch_user(uid)
        await interaction.guild.unban(user)
        bot.data["banned"] = [x for x in bot.data["banned"] if x != uid]
        bot.save_data(bot.data["banned"], bot.data_paths["banned"])
        embed = discord.Embed(title="Member Unbanned", description=f"{user} was unbanned.", color=discord.Color.green())
        embed.add_field(name="Moderator", value=interaction.user.mention)
        await interaction.response.send_message(embed=embed)
        await bot.log_admin_action("unban", user, "Unbanned by admin", interaction.user)
    except discord.NotFound:
        await interaction.response.send_message("User not found or not banned.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("Missing permission to unban.", ephemeral=True)

@bot.tree.command(name="mute", description="Mute a member for a number of minutes")
@app_commands.describe(member="Member to mute", duration="Duration in minutes", reason="Reason")
@app_commands.checks.has_permissions(manage_roles=True)
async def mute(interaction: discord.Interaction, member: discord.Member, duration: int, reason: str = "No reason provided."):
    if member.id == interaction.user.id:
        await interaction.response.send_message("You cannot mute yourself.", ephemeral=True)
        return
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message("You cannot mute someone with a higher or equal role.", ephemeral=True)
        return
    guild = interaction.guild
    mute_role = discord.utils.get(guild.roles, name="Muted")
    if not mute_role:
        try:
            mute_role = await guild.create_role(name="Muted", reason="Create mute role")
            # set channel overrides
            for ch in guild.channels:
                try:
                    await ch.set_permissions(mute_role, speak=False, send_messages=False, add_reactions=False)
                except Exception:
                    # per-channel perm set might fail due to categories or private channels
                    pass
        except discord.Forbidden:
            await interaction.response.send_message("I don't have permission to create the 'Muted' role.", ephemeral=True)
            return
    try:
        await member.add_roles(mute_role, reason=reason)
        end_time = int(time.time()) + max(1, duration) * 60
        bot.data["muted"][str(member.id)] = {"end_time": end_time, "guild_id": guild.id}
        bot.save_data(bot.data["muted"], bot.data_paths["muted"])
        embed = discord.Embed(title="Member Muted", description=f"{member.mention} muted for {duration} minutes.", color=discord.Color.orange())
        embed.add_field(name="Moderator", value=interaction.user.mention)
        embed.add_field(name="Reason", value=reason, inline=False)
        await interaction.response.send_message(embed=embed)
        await bot.log_admin_action("mute", member, reason, interaction.user)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to add roles to that user.", ephemeral=True)

@bot.tree.command(name="unmute", description="Unmute a member")
@app_commands.describe(member="Member to unmute")
@app_commands.checks.has_permissions(manage_roles=True)
async def unmute(interaction: discord.Interaction, member: discord.Member):
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message("You cannot unmute someone with a higher or equal role.", ephemeral=True)
        return
    mute_role = discord.utils.get(interaction.guild.roles, name="Muted")
    if mute_role and mute_role in member.roles:
        try:
            await member.remove_roles(mute_role, reason="Unmuted by admin.")
            if str(member.id) in bot.data["muted"]:
                del bot.data["muted"][str(member.id)]
                bot.save_data(bot.data["muted"], bot.data_paths["muted"])
            embed = discord.Embed(title="Member Unmuted", description=f"{member.mention} has been unmuted.", color=discord.Color.green())
            embed.add_field(name="Moderator", value=interaction.user.mention)
            await interaction.response.send_message(embed=embed)
            await bot.log_admin_action("unmute", member, "Unmuted by admin", interaction.user)
        except discord.Forbidden:
            await interaction.response.send_message("I don't have permissions to remove that role.", ephemeral=True)
    else:
        await interaction.response.send_message("This user is not muted.", ephemeral=True)

@bot.tree.command(name="purge", description="Delete messages from the current channel")
@app_commands.describe(limit="Messages to delete (max 100)")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge(interaction: discord.Interaction, limit: int):
    if limit < 1 or limit > 100:
        await interaction.response.send_message("Limit must be between 1 and 100.", ephemeral=True)
        return
    await interaction.response.defer()
    try:
        deleted = await interaction.channel.purge(limit=limit)
        await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)
    except Exception:
        await interaction.followup.send("Failed to purge messages (missing permissions?).", ephemeral=True)

# -- INFO --
@bot.tree.command(name="userinfo", description="Get info about a user")
@app_commands.describe(member="Member (optional)")
async def userinfo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    embed = discord.Embed(title=f"User Info — {member}", color=member.color)
    avatar_url = member.avatar.url if getattr(member, "avatar", None) else member.default_avatar.url
    embed.set_thumbnail(url=avatar_url)
    embed.add_field(name="ID", value=str(member.id))
    embed.add_field(name="Joined Server", value=member.joined_at.strftime("%Y-%m-%d %H:%M:%S") if member.joined_at else "Unknown")
    embed.add_field(name="Joined Discord", value=member.created_at.strftime("%Y-%m-%d %H:%M:%S"))
    roles = [r.mention for r in member.roles if r.name != "@everyone"]
    if roles:
        embed.add_field(name="Roles", value=", ".join(roles), inline=False)
    level = bot.data["levels"].get(str(member.id))
    if level:
        embed.add_field(name="Level", value=f"{level.get('level',0)} (XP: {level.get('xp',0)})")
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="serverinfo", description="Get server information")
async def serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    embed = discord.Embed(title=f"Server Info — {g.name}", color=discord.Color.blue())
    if g.icon:
        embed.set_thumbnail(url=g.icon.url)
    embed.add_field(name="Owner", value=g.owner.mention)
    embed.add_field(name="Members", value=str(g.member_count))
    embed.add_field(name="Channels", value=f"{len(g.text_channels)} Text / {len(g.voice_channels)} Voice")
    embed.add_field(name="Roles", value=str(len(g.roles)))
    embed.add_field(name="Created", value=g.created_at.strftime("%Y-%m-%d %H:%M:%S"))
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="level", description="Check someone's level")
@app_commands.describe(member="Member (optional)")
async def level(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    data = bot.data["levels"].get(str(member.id))
    if not data:
        await interaction.response.send_message(f"{member.mention} has no XP yet.", ephemeral=True)
        return
    lvl = data.get("level", 0)
    xp = data.get("xp", 0)
    xp_needed = 5 * (lvl ** 2) + 50
    progress = (xp / xp_needed * 100) if xp_needed else 0
    embed = discord.Embed(title=f"Level — {member}", color=discord.Color.gold())
    avatar = member.avatar.url if getattr(member, "avatar", None) else member.default_avatar.url
    embed.set_thumbnail(url=avatar)
    embed.add_field(name="Current Level", value=f"**{lvl}**")
    embed.add_field(name="XP", value=f"**{xp}** / {xp_needed}")
    embed.add_field(name="Progress", value=f"{progress:.2f}%", inline=False)
    await interaction.response.send_message(embed=embed)

# -- UTILITY & SETTINGS --
@bot.tree.command(name="help", description="Show a list of commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(title="Ultimate Bot Commands", description="Here are all the available commands.", color=discord.Color.blue())
    embed.add_field(name="Moderation", value="`/kick` `/ban` `/unban` `/mute` `/unmute` `/purge`", inline=False)
    embed.add_field(name="Information", value="`/userinfo` `/serverinfo` `/level` `/ping`", inline=False)
    embed.add_field(name="Utility", value="`/set_autorole` `/set_log_channel` `/giveaway` `/set_staff` `/toggle_raid_mode` `/set_api_cooldown` `/set_level_role`", inline=False)
    embed.set_footer(text="More commands will be added soon!")
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="ping", description="Check the bot's latency")
async def ping(interaction: discord.Interaction):
    latency = round(bot.latency * 1000)
    await interaction.response.send_message(f"Pong! Latency: {latency}ms")

@bot.tree.command(name="toggle_raid_mode", description="Toggle raid mode to prevent new members and messages")
@check_is_staff_or_admin()
async def toggle_raid_mode(interaction: discord.Interaction):
    bot.raid_mode_active = not bot.raid_mode_active
    status = "activated" if bot.raid_mode_active else "deactivated"
    await interaction.response.send_message(f"Raid mode has been {status}.")
    await bot.log_admin_action("toggle_raid_mode", bot.user, f"Raid mode {status}", interaction.user)

@bot.tree.command(name="giveaway", description="Start a new giveaway")
@app_commands.describe(prize="Prize for the giveaway", duration="Duration in minutes")
@check_is_staff_or_admin()
async def giveaway(interaction: discord.Interaction, prize: str, duration: int):
    end_time_ts = int(time.time()) + max(1, duration) * 60
    end_time_dt = datetime.fromtimestamp(end_time_ts)
    embed = discord.Embed(
        title=f"🎉 Giveaway: {prize}",
        description=f"React with 🎉 to enter!\nEnds: <t:{end_time_ts}:R> (<t:{end_time_ts}:F>)",
        color=discord.Color.gold()
    )
    embed.set_footer(text=f"Hosted by {interaction.user.display_name}")
    try:
        await interaction.response.send_message(embed=embed)
        message = await interaction.original_response()
        await message.add_reaction("🎉")

        bot.data["giveaways"][str(message.id)] = {
            "prize": prize,
            "end_time": end_time_ts,
            "channel_id": interaction.channel.id,
            "guild_id": interaction.guild.id
        }
        bot.save_data(bot.data["giveaways"], bot.data_paths["giveaways"])
    except Exception as e:
        logger.exception("Failed to start giveaway: %s", e)
        await interaction.response.send_message("Failed to start the giveaway.", ephemeral=True)

# -- SETTINGS --
@bot.tree.command(name="set_autorole", description="Set a role for new members to receive")
@app_commands.describe(role="The role to set as the autorole")
@check_is_staff_or_admin()
async def set_autorole(interaction: discord.Interaction, role: discord.Role):
    bot.data["settings"]["autorole"] = role.id
    bot.save_data(bot.data["settings"], bot.data_paths["settings"])
    await interaction.response.send_message(f"Autorole set to **{role.name}**.")
    await bot.log_admin_action("set_autorole", role, "Set new autorole", interaction.user)

@bot.tree.command(name="set_log_channel", description="Set the channel for moderation logs")
@app_commands.describe(channel="The text channel for logging")
@check_is_staff_or_admin()
async def set_log_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    bot.data["settings"]["log_channel"] = channel.id
    bot.save_data(bot.data["settings"], bot.data_paths["settings"])
    await interaction.response.send_message(f"Moderation log channel set to **{channel.name}**.")
    await bot.log_admin_action("set_log_channel", channel, "Set new log channel", interaction.user)

@bot.tree.command(name="set_staff", description="Add or remove a staff member")
@app_commands.describe(member="The member to add/remove", action="Action to perform", staff_role="Role to check for staff status")
@app_commands.choices(action=[
    app_commands.Choice(name="add", value="add"),
    app_commands.Choice(name="remove", value="remove")
])
@check_is_owner()
async def set_staff(interaction: discord.Interaction, member: discord.Member, action: app_commands.Choice[str]):
    staff_ids = bot.data["settings"].get("staff_ids", [])
    if action.value == "add":
        if member.id in staff_ids:
            await interaction.response.send_message(f"{member.mention} is already a staff member.")
        else:
            staff_ids.append(member.id)
            bot.staff_ids.add(member.id)
            bot.data["settings"]["staff_ids"] = staff_ids
            bot.save_data(bot.data["settings"], bot.data_paths["settings"])
            await interaction.response.send_message(f"Added {member.mention} as a staff member.")
            await bot.log_admin_action("add_staff", member, "Added to staff list", interaction.user)
    elif action.value == "remove":
        if member.id not in staff_ids:
            await interaction.response.send_message(f"{member.mention} is not in the staff list.")
        else:
            staff_ids.remove(member.id)
            bot.staff_ids.remove(member.id)
            bot.data["settings"]["staff_ids"] = staff_ids
            bot.save_data(bot.data["settings"], bot.data_paths["settings"])
            await interaction.response.send_message(f"Removed {member.mention} from the staff list.")
            await bot.log_admin_action("remove_staff", member, "Removed from staff list", interaction.user)

@bot.tree.command(name="set_api_cooldown", description="Set the cooldown for Gemini API calls in seconds")
@app_commands.describe(cooldown="New cooldown duration in seconds (e.g., 2.0)")
@check_is_owner()
async def set_api_cooldown(interaction: discord.Interaction, cooldown: float):
    if cooldown < 0.1:
        await interaction.response.send_message("Cooldown must be at least 0.1 seconds.", ephemeral=True)
        return
    bot.api_cooldown = cooldown
    bot.data["settings"]["api_cooldown"] = cooldown
    bot.save_data(bot.data["settings"], bot.data_paths["settings"])
    await interaction.response.send_message(f"API cooldown set to {cooldown} seconds.")
    await bot.log_admin_action("set_api_cooldown", bot.user, f"API cooldown set to {cooldown}s", interaction.user)

@bot.tree.command(name="set_level_role", description="Set a role reward for a specific level")
@app_commands.describe(level="The required level to get the role", role="The role to give")
@check_is_staff_or_admin()
async def set_level_role(interaction: discord.Interaction, level: int, role: discord.Role):
    if level < 1:
        await interaction.response.send_message("Level must be a positive integer.", ephemeral=True)
        return
    level_roles = bot.data["settings"].get("level_roles", {})
    level_roles[str(level)] = role.id
    bot.data["settings"]["level_roles"] = level_roles
    bot.save_data(bot.data["settings"], bot.data_paths["settings"])
    await interaction.response.send_message(f"Set role **{role.name}** as a reward for reaching level **{level}**.")
    await bot.log_admin_action("set_level_role", role, f"Set as reward for level {level}", interaction.user)

@bot.tree.command(name="remove_level_role", description="Remove a level-based role reward")
@app_commands.describe(level="The level to remove the role reward from")
@check_is_staff_or_admin()
async def remove_level_role(interaction: discord.Interaction, level: int):
    level_roles = bot.data["settings"].get("level_roles", {})
    if str(level) in level_roles:
        del level_roles[str(level)]
        bot.data["settings"]["level_roles"] = level_roles
        bot.save_data(bot.data["settings"], bot.data_paths["settings"])
        await interaction.response.send_message(f"Removed level reward for level **{level}**.")
        await bot.log_admin_action("remove_level_role", bot.user, f"Removed role reward for level {level}", interaction.user)
    else:
        await interaction.response.send_message(f"No role reward found for level **{level}**.", ephemeral=True)

# ---------------------------------------------------------
# Run bot
# ---------------------------------------------------------
if __name__ == "__main__":
    bot.run(DISCORD_TOKEN, log_handler=None)