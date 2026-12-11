"""Guild voice connection manager: zombie VoiceClient cleanup, auto-join/leave, and PCM playback."""

import asyncio
from typing import Callable, Optional

import discord

from .audio import PCMMixerSource
from .store import SoundConfigStore
from .utils import (
    DEFAULT_AUTO_JOIN_MIN_USERS,
    DEFAULT_GLOBAL_VOLUME,
    DEFAULT_LEAVE_DELAY_SEC,
)


class VoiceManager:
    """Manages guild voice connections, zombie VoiceClient recovery, auto-join/leave, and PCM playback."""

    def __init__(self, store: SoundConfigStore):
        self.store = store
        self._voice_locks: dict[int, asyncio.Lock] = {}
        self._join_tasks: dict[int, asyncio.Task] = {}
        self._leave_tasks: dict[int, asyncio.Task] = {}
        self._mixers: dict[int, PCMMixerSource] = {}

    def get_voice_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._voice_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._voice_locks[guild_id] = lock
        return lock

    @staticmethod
    def non_bot_count(channel: discord.abc.GuildChannel) -> int:
        members = getattr(channel, "members", [])
        return sum(1 for m in members if not m.bot)

    @staticmethod
    def ensure_opus_loaded() -> None:
        if not discord.opus.is_loaded():
            discord.opus._load_default()

    def cancel_join_timer(self, guild_id: int) -> None:
        task = self._join_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    def cancel_leave_timer(self, guild_id: int) -> None:
        task = self._leave_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    async def connect_or_move(self, channel: discord.VoiceChannel) -> discord.VoiceClient:
        """Connect to a voice channel or move an existing client, cleaning up stale sessions."""
        guild = channel.guild
        # Serialize connect/move/play per guild to prevent overlapping VoiceClient races
        lock = self.get_voice_lock(guild.id)
        async with lock:
            self.cancel_leave_timer(guild.id)
            vc = guild.voice_client
            if vc is not None:
                if vc.is_connected():
                    if vc.channel and vc.channel.id != channel.id:
                        await vc.move_to(channel)
                    return vc
                # Force-disconnect zombie VoiceClient (object present but socket dropped)
                print(
                    f"[SoundFX] Cleaning up stale VoiceClient before connecting in {guild.name} ({guild.id})",
                    flush=True,
                )
                self._mixers.pop(guild.id, None)
                try:
                    await vc.disconnect(force=True)
                except Exception as e:
                    print(f"[SoundFX] Stale disconnect error in {guild.id}: {e}", flush=True)
            try:
                return await channel.connect(self_deaf=False, self_mute=False, timeout=20.0)
            except Exception:
                stale_vc = guild.voice_client
                if stale_vc is not None and not stale_vc.is_connected():
                    try:
                        await stale_vc.disconnect(force=True)
                    except Exception:
                        pass
                raise

    async def disconnect_guild(self, guild: discord.Guild) -> bool:
        """Cancel pending voice timers and forcefully disconnect from the guild voice channel."""
        lock = self.get_voice_lock(guild.id)
        async with lock:
            self.cancel_join_timer(guild.id)
            self.cancel_leave_timer(guild.id)
            self._mixers.pop(guild.id, None)
            vc = guild.voice_client
            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception as e:
                    print(f"[SoundFX] Force disconnect error in {guild.id}: {e}", flush=True)
                return True
            return False

    async def handle_bot_voice_drop(self, guild: discord.Guild) -> None:
        """Clean up mixer state and any lingering VoiceClient after an unexpected voice drop."""
        self.cancel_leave_timer(guild.id)
        self._mixers.pop(guild.id, None)
        lock = self.get_voice_lock(guild.id)
        # Skip cleanup when another connect/move holds the guild lock
        if not lock.locked():
            vc = guild.voice_client
            if vc is not None and not vc.is_connected():
                try:
                    await vc.disconnect(force=True)
                except Exception as e:
                    print(f"[SoundFX] Cleanup after voice drop error in {guild.id}: {e}", flush=True)

    def find_auto_join_channel(self, guild: discord.Guild, min_users: int) -> Optional[discord.VoiceChannel]:
        """Return the most populated joinable voice channel meeting min_users."""
        best_channel = None
        best_count = 0
        for vc_channel in guild.voice_channels:
            count = self.non_bot_count(vc_channel)
            if count >= min_users and count > best_count:
                perms = vc_channel.permissions_for(guild.me)
                if perms.connect and perms.speak:
                    best_channel = vc_channel
                    best_count = count
        return best_channel

    def schedule_auto_join(self, guild: discord.Guild, delay: float = 2.0) -> None:
        """Debounce and schedule auto-joining a qualifying voice channel."""
        if guild.id in self._join_tasks and not self._join_tasks[guild.id].done():
            return

        async def _runner():
            try:
                await asyncio.sleep(delay)
                cfg = self.store.get_guild(guild.id)
                if not cfg.get("auto_join", True):
                    return
                vc = guild.voice_client
                if vc and vc.is_connected():
                    return
                target = self.find_auto_join_channel(
                    guild,
                    int(cfg.get("min_users", DEFAULT_AUTO_JOIN_MIN_USERS)),
                )
                if target is not None:
                    await self.connect_or_move(target)
                    print(f"[SoundFX] Auto-joined {guild.name} / {target.name}", flush=True)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[SoundFX] Auto-join error in {guild.id}: {e}", flush=True)
            finally:
                self._join_tasks.pop(guild.id, None)

        self._join_tasks[guild.id] = asyncio.create_task(_runner())

    def schedule_auto_leave(self, guild: discord.Guild) -> None:
        """Schedule disconnecting after leave_delay_sec if the voice channel stays empty."""
        if guild.id in self._leave_tasks and not self._leave_tasks[guild.id].done():
            return

        delay = float(self.store.get_guild(guild.id).get("leave_delay_sec", DEFAULT_LEAVE_DELAY_SEC))

        async def _runner():
            try:
                await asyncio.sleep(delay)
                vc = guild.voice_client
                if vc and vc.is_connected() and vc.channel:
                    if self.non_bot_count(vc.channel) == 0:
                        await self.disconnect_guild(guild)
                        print(f"[SoundFX] Auto-left empty channel in {guild.name}", flush=True)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[SoundFX] Auto-leave error in {guild.id}: {e}", flush=True)
            finally:
                self._leave_tasks.pop(guild.id, None)

        self._leave_tasks[guild.id] = asyncio.create_task(_runner())

    async def evaluate_guild_voice(self, guild: discord.Guild) -> None:
        """Re-evaluate auto-join or auto-leave state after a voice state change."""
        cfg = self.store.get_guild(guild.id)
        vc = guild.voice_client
        if vc and vc.is_connected() and vc.channel:
            if self.non_bot_count(vc.channel) == 0:
                self.schedule_auto_leave(guild)
            else:
                self.cancel_leave_timer(guild.id)
            return

        if cfg.get("auto_join", True):
            min_users = int(cfg.get("min_users", DEFAULT_AUTO_JOIN_MIN_USERS))
            if self.find_auto_join_channel(guild, min_users) is not None:
                self.schedule_auto_join(guild)

    async def play_pcm(
        self,
        guild: discord.Guild,
        pcm_bytes: bytes,
        track_vol_getter: Callable[[], Optional[float]],
    ) -> None:
        """Overlay PCM audio onto the active guild mixer or start a new playback stream."""
        try:
            self.ensure_opus_loaded()
        except Exception as e:
            print(f"[SoundFX] Failed loading opus: {e}", flush=True)
            return

        lock = self.get_voice_lock(guild.id)
        async with lock:
            vc = guild.voice_client
            if not vc or not vc.is_connected():
                return
            # Append to the running mixer for overlapping SFX; otherwise start a fresh mixer
            mixer = self._mixers.get(guild.id)
            if mixer is not None and vc.is_playing():
                if mixer.try_add_track(pcm_bytes, track_vol_getter):
                    return

            new_mixer = PCMMixerSource(
                get_volume=lambda gid=guild.id: self.store.get_guild(gid).get(
                    "global_volume", DEFAULT_GLOBAL_VOLUME
                )
            )
            new_mixer.try_add_track(pcm_bytes, track_vol_getter)
            self._mixers[guild.id] = new_mixer

            def _after_play(err):
                if err:
                    print(f"[SoundFX] Playback error ({guild.id}): {err}", flush=True)
                if self._mixers.get(guild.id) is new_mixer:
                    self._mixers.pop(guild.id, None)

            try:
                vc.play(new_mixer, after=_after_play)
            except Exception as e:
                self._mixers.pop(guild.id, None)
                print(f"[SoundFX] vc.play failed ({guild.id}): {e}", flush=True)
