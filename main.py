"""Entry point for the Discord bot: loads feature cogs and runs the client."""

import os

import discord
from discord.ext import commands
from dotenv import load_dotenv

from cogs.daily_avatar import AvatarStateStore, DailyAvatarCog
from cogs.sound_fx import SoundConfigStore, SoundFXCog
from cogs.spycheck import SpycheckCog

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
DATA_DIR = os.path.join(BASE_DIR, "data")

load_dotenv(os.path.join(BASE_DIR, ".env"))
DISCORD_BOT_API_KEY = os.getenv("DISCORD_BOT_API_KEY")


class MyBot(commands.Bot):
    """Discord Bot client configured with required gateway intents."""

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        """Register feature cogs and sync slash commands with Discord."""
        await self.add_cog(SpycheckCog(self, assets_dir=ASSETS_DIR))
        await self.add_cog(SoundFXCog(self, store=SoundConfigStore(DATA_DIR)))
        await self.add_cog(DailyAvatarCog(self, store=AvatarStateStore(DATA_DIR)))
        await self.tree.sync()
        print("명령어 동기화 완료", flush=True)


bot = MyBot()


@bot.event
async def on_ready():
    print(f"Login as: {bot.user.name}", flush=True)


if __name__ == "__main__":
    bot.run(DISCORD_BOT_API_KEY)
