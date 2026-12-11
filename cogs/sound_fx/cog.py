"""SoundFX Discord Cog: voice listeners, emoji/sticker trigger dispatch, and slash commands."""

import asyncio
import os
import time
from typing import Literal, Optional, Union
import uuid

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from .audio import PCMCache, convert_and_normalize_to_pcm
from .store import SoundConfigStore
from .utils import (
    ALLOWED_AUDIO_EXTS,
    DEFAULT_AUTO_JOIN_MIN_USERS,
    DEFAULT_COOLDOWN_SEC,
    DEFAULT_GLOBAL_VOLUME,
    MAX_EMOJI_IMAGE_BYTES,
    MAX_SOUND_NAME_LEN,
    MAX_SOUNDS_PER_GUILD,
    MAX_UPLOAD_BYTES,
    STICKER_WAIT_TIMEOUT_SEC,
    _format_sound_list_messages,
    _split_lines_for_messages,
    parse_custom_emoji,
    parse_message_trigger,
    parse_standalone_emoji,
    sanitize_emoji_name,
    shrink_static_emoji_if_needed,
    validate_emoji_name,
)
from .voice import VoiceManager


class CancelStickerView(discord.ui.View):
    """Ephemeral cancel button view while waiting for sticker capture."""

    def __init__(self, user_id: int, cancel_event: asyncio.Event, timeout: float = STICKER_WAIT_TIMEOUT_SEC):
        super().__init__(timeout=timeout)
        self.user_id = user_id
        self.cancel_event = cancel_event
        self.cancelled_by_user = False

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary, emoji="❌")
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("명령어를 실행한 사용자만 취소할 수 있습니다.", ephemeral=True)
            return
        self.cancelled_by_user = True
        self.cancel_event.set()
        await interaction.response.edit_message(content="❌ 스티커 트리거 등록을 취소했습니다.", view=None)
        self.stop()


class SoundFXCog(commands.Cog):
    """Voice auto-join/leave and emoji/sticker triggered Sound FX Cog."""

    def __init__(self, bot: commands.Bot, store: Optional[SoundConfigStore] = None):
        self.bot = bot
        self.store = store or SoundConfigStore()
        self.pcm_cache = PCMCache()
        self.voice = VoiceManager(self.store)

        self._user_cooldowns: dict[tuple[int, int], float] = {}
        self._pending_sticker_users: set[tuple[int, int]] = set()

        self._guild_sb_cache: dict[int, tuple[float, list[discord.SoundboardSound]]] = {}
        self._default_sb_cache: Optional[tuple[float, list[discord.SoundboardDefaultSound]]] = None
        self._initial_scan_done = False

    # --- Soundboard Cache & Playback Helpers ---
    async def _get_guild_soundboard_sounds(
        self, guild: discord.Guild, force: bool = False
    ) -> list[discord.SoundboardSound]:
        """Fetch guild soundboard sounds with a 60s TTL cache."""
        now = time.monotonic()
        cached = self._guild_sb_cache.get(guild.id)
        if not force and cached and (now - cached[0]) < 60.0:
            return cached[1]
        try:
            sounds = list(await guild.fetch_soundboard_sounds())
            self._guild_sb_cache[guild.id] = (now, sounds)
            return sounds
        except Exception as e:
            print(f"[SoundFX] fetch_soundboard_sounds error ({guild.id}): {e}", flush=True)
            return cached[1] if cached else []

    async def _get_default_soundboard_sounds(self, force: bool = False) -> list[discord.SoundboardDefaultSound]:
        """Fetch Discord default soundboard sounds with a 300s TTL cache."""
        now = time.monotonic()
        if not force and self._default_sb_cache and (now - self._default_sb_cache[0]) < 300.0:
            return self._default_sb_cache[1]
        try:
            sounds = list(await self.bot.fetch_soundboard_default_sounds())
            self._default_sb_cache = (now, sounds)
            return sounds
        except Exception as e:
            print(f"[SoundFX] fetch_soundboard_default_sounds error: {e}", flush=True)
            return self._default_sb_cache[1] if self._default_sb_cache else []

    async def _resolve_sound_selection(self, guild: discord.Guild, value: str) -> Optional[dict]:
        """Resolve an autocomplete value or plain name into a trigger sound payload."""
        cfg = self.store.get_guild(guild.id)
        custom_sounds = cfg["custom_sounds"]

        if value.startswith("custom:"):
            sound_id = value.split(":", 1)[1]
            if sound_id in custom_sounds:
                return {
                    "sound_type": "custom",
                    "sound_id": sound_id,
                    "sound_name": custom_sounds[sound_id]["name"],
                }
            return None

        if value.startswith("native_guild:"):
            sid = value.split(":", 1)[1]
            for s in await self._get_guild_soundboard_sounds(guild):
                if str(s.id) == sid:
                    return {
                        "sound_type": "native",
                        "sound_id": str(s.id),
                        "sound_name": s.name,
                        "is_default": False,
                        "source_guild_id": guild.id,
                    }
            return None

        if value.startswith("native_default:"):
            sid = value.split(":", 1)[1]
            for s in await self._get_default_soundboard_sounds():
                if str(s.id) == sid:
                    return {
                        "sound_type": "native",
                        "sound_id": str(s.id),
                        "sound_name": s.name,
                        "is_default": True,
                    }
            return None

        lowered = value.strip().lower()
        for sound_id, meta in custom_sounds.items():
            if meta["name"].lower() == lowered:
                return {
                    "sound_type": "custom",
                    "sound_id": sound_id,
                    "sound_name": meta["name"],
                }
        for s in await self._get_guild_soundboard_sounds(guild):
            if s.name.lower() == lowered or str(s.id) == lowered:
                return {
                    "sound_type": "native",
                    "sound_id": str(s.id),
                    "sound_name": s.name,
                    "is_default": False,
                    "source_guild_id": guild.id,
                }
        for s in await self._get_default_soundboard_sounds():
            if s.name.lower() == lowered or str(s.id) == lowered:
                return {
                    "sound_type": "native",
                    "sound_id": str(s.id),
                    "sound_name": s.name,
                    "is_default": True,
                }
        return None

    async def _play_trigger(self, guild: discord.Guild, vc: discord.VoiceClient, trigger_entry: dict) -> None:
        """Dispatch a matched trigger to Discord native soundboard API or custom PCM mixer."""
        sound_type = trigger_entry.get("sound_type")
        if sound_type == "native":
            sound_id = str(trigger_entry["sound_id"])
            is_default = bool(trigger_entry.get("is_default", False))
            sound_obj = None
            if is_default:
                for s in await self._get_default_soundboard_sounds():
                    if str(s.id) == sound_id:
                        sound_obj = s
                        break
            else:
                src_gid = trigger_entry.get("source_guild_id")
                target_guild = self.bot.get_guild(int(src_gid)) if src_gid else guild
                if target_guild is None:
                    print(f"[SoundFX] Source guild {src_gid} not found for native sound {sound_id}", flush=True)
                    return
                for s in await self._get_guild_soundboard_sounds(target_guild):
                    if str(s.id) == sound_id:
                        sound_obj = s
                        break
            if sound_obj is None:
                print(f"[SoundFX] Native sound {sound_id} not found in guild {guild.id}", flush=True)
                return
            try:
                await vc.channel.send_sound(sound_obj)
            except discord.HTTPException as e:
                print(f"[SoundFX] Native send_sound failed ({guild.id}): {e}", flush=True)
            return

        if sound_type == "custom":
            cfg = self.store.get_guild(guild.id)
            sound_id = trigger_entry.get("sound_id")
            meta = cfg["custom_sounds"].get(sound_id)
            if not meta:
                return
            pcm_path = self.store.resolve_sound_path(guild.id, meta["file"])
            if not os.path.exists(pcm_path):
                print(f"[SoundFX] Missing PCM file: {pcm_path}", flush=True)
                return
            try:
                pcm_bytes = await self.pcm_cache.async_get(pcm_path)
            except Exception as e:
                print(f"[SoundFX] Failed reading PCM {pcm_path}: {e}", flush=True)
                return

            track_vol_getter = (
                lambda gid=guild.id, sid=sound_id: self.store.get_guild(gid)
                .get("custom_sounds", {})
                .get(sid, {})
                .get("volume")
            )
            await self.voice.play_pcm(guild, pcm_bytes, track_vol_getter)

    # --- Event Listeners ---
    @commands.Cog.listener()
    async def on_ready(self):
        if self._initial_scan_done:
            return
        self._initial_scan_done = True
        await self._get_default_soundboard_sounds()
        for guild in self.bot.guilds:
            try:
                await self.store.async_sync_guild_name(guild.id, guild.name)
            except Exception as e:
                print(f"[SoundFX] Failed syncing guild name ({guild.id}): {e}", flush=True)
            await self.voice.evaluate_guild_voice(guild)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        guild = member.guild
        if member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                await self.voice.handle_bot_voice_drop(guild)
            elif after.channel is not None:
                await self.voice.evaluate_guild_voice(guild)
            return

        if before.channel == after.channel:
            return

        await self.voice.evaluate_guild_voice(guild)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # KamiBot-safe: reject bots immediately, snapshot synchronously before any await,
        # and never fetch/reply/react to the original message.
        if message.author.bot or not message.guild:
            return

        guild = message.guild
        guild_id = guild.id
        channel_id = message.channel.id
        author_id = message.author.id
        author_voice = getattr(message.author, "voice", None)
        author_vc_id = author_voice.channel.id if author_voice and author_voice.channel else None
        content = message.content
        stickers = list(message.stickers)
        attachments = list(message.attachments)

        if (guild_id, author_id) in self._pending_sticker_users:
            return

        cfg = self.store.get_guild(guild_id)
        if channel_id not in cfg.get("allowed_channel_ids", []):
            return

        parsed = parse_message_trigger(content, stickers, attachments)
        if parsed is None:
            return

        trigger_key, _ = parsed
        trigger_entry = cfg.get("triggers", {}).get(trigger_key)
        if trigger_entry is None:
            return

        vc = guild.voice_client
        if not vc or not vc.is_connected() or not vc.channel:
            return
        if author_vc_id != vc.channel.id:
            return

        cooldown_sec = float(cfg.get("cooldown_sec", DEFAULT_COOLDOWN_SEC))
        now = time.monotonic()
        cd_key = (guild_id, author_id)
        last_ts = self._user_cooldowns.get(cd_key, 0.0)
        if (now - last_ts) < cooldown_sec:
            return
        self._user_cooldowns[cd_key] = now

        await self._play_trigger(guild, vc, trigger_entry)

    # --- Display & Autocomplete Helpers ---
    def _resolve_trigger_display(self, tkey: str, entry: dict) -> str:
        """Format a trigger key for display, preferring live bot-cached emoji/sticker names."""
        if tkey.startswith("custom_emoji:"):
            try:
                eid = int(tkey.split(":", 1)[1])
                em = self.bot.get_emoji(eid)
                if em is not None:
                    return str(em)
            except ValueError:
                pass
        elif tkey.startswith("sticker:"):
            try:
                sid = int(tkey.split(":", 1)[1])
                st = self.bot.get_sticker(sid)
                if st is not None:
                    return f"스티커: {st.name}"
            except ValueError:
                pass
        return entry.get("display", tkey)

    @staticmethod
    def _resolve_trigger_sound_name(
        cfg: dict,
        entry: dict,
        guild_sb_maps: dict[int, dict[str, str]],
        default_sb_map: dict[str, str],
        current_guild_id: int,
    ) -> str:
        """Resolve the current display name for a trigger's target custom or native sound."""
        sound_type = entry.get("sound_type")
        sid = str(entry.get("sound_id", ""))
        if sound_type == "custom":
            meta = cfg.get("custom_sounds", {}).get(sid)
            if meta:
                return meta.get("name", entry.get("sound_name", "?"))
        elif sound_type == "native":
            if entry.get("is_default"):
                if sid in default_sb_map:
                    return default_sb_map[sid]
            else:
                src_gid = int(entry.get("source_guild_id") or current_guild_id)
                sb_map = guild_sb_maps.get(src_gid, {})
                if sid in sb_map:
                    return sb_map[sid]
        return entry.get("sound_name", entry.get("sound_id", "?"))

    def _resolve_source_trigger_key(
        self, src_cfg: dict, raw_input: str
    ) -> tuple[Optional[str], Optional[str]]:
        """Resolve an autocomplete trigger key OR typed sound/emoji name to a source trigger key."""
        src_triggers = src_cfg.get("triggers", {})
        raw = (raw_input or "").strip()
        if not raw:
            return None, "❌ 가져올 `트리거`를 입력하거나 자동완성 목록에서 선택해 주세요."

        if raw in src_triggers:
            return raw, None

        parsed = parse_standalone_emoji(raw)
        if parsed and parsed[0] in src_triggers:
            return parsed[0], None

        q = raw.lower()
        q_emoji = q.strip(":")
        custom_sounds = src_cfg.get("custom_sounds", {})
        matches: list[str] = []

        for tkey, entry in src_triggers.items():
            if entry.get("sound_type") == "custom":
                meta = custom_sounds.get(str(entry.get("sound_id", "")))
                sname = meta.get("name", entry.get("sound_name", "")) if meta else entry.get("sound_name", "")
            else:
                sname = entry.get("sound_name", "")

            matched = (sname.lower() == q)
            if not matched and tkey.startswith("custom_emoji:"):
                parsed_disp = parse_custom_emoji(entry.get("display", ""))
                em_name = parsed_disp[1] if parsed_disp else ""
                try:
                    cached = self.bot.get_emoji(int(tkey.split(":", 1)[1]))
                    if cached is not None:
                        em_name = cached.name
                except ValueError:
                    pass
                if em_name and em_name.lower() == q_emoji:
                    matched = True

            if matched:
                matches.append(tkey)

        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return (
                None,
                f"⚠️ `{raw}`에 해당하는 트리거가 {len(matches)}개 있습니다. `트리거` 칸의 자동완성 목록에서 원하는 항목을 선택해 주세요.",
            )
        return (
            None,
            "❌ 원본 서버에서 해당 트리거를 찾을 수 없습니다. `트리거` 칸의 자동완성 목록에서 선택해 주세요.",
        )

    async def _ac_custom_sounds(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        cfg = self.store.get_guild(interaction.guild.id)
        q = current.lower()
        choices = []
        for sound_id, meta in cfg["custom_sounds"].items():
            name = meta["name"]
            if q in name.lower():
                choices.append(app_commands.Choice(name=f"{name} ({meta['duration_sec']}초)", value=sound_id))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_all_sounds(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        q = current.lower()
        choices: list[app_commands.Choice[str]] = []

        cfg = self.store.get_guild(interaction.guild.id)
        for sound_id, meta in cfg["custom_sounds"].items():
            label = f"[커스텀] {meta['name']}"
            if q in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=f"custom:{sound_id}"))
                if len(choices) >= 25:
                    return choices

        for s in await self._get_guild_soundboard_sounds(interaction.guild):
            label = f"[서버] {s.name}"
            if q in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=f"native_guild:{s.id}"))
                if len(choices) >= 25:
                    return choices

        for s in await self._get_default_soundboard_sounds():
            label = f"[기본] {s.name}"
            if q in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=f"native_default:{s.id}"))
                if len(choices) >= 25:
                    return choices

        return choices

    async def _ac_triggers(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        cfg = self.store.get_guild(interaction.guild.id)
        guild_sb_maps = {
            gid: {str(s.id): s.name for s in cached[1]}
            for gid, cached in self._guild_sb_cache.items()
        }
        default_sb_map = {str(s.id): s.name for s in self._default_sb_cache[1]} if self._default_sb_cache else {}

        q = current.lower()
        choices = []
        for tkey, entry in cfg["triggers"].items():
            display = self._resolve_trigger_display(tkey, entry)
            sound_name = self._resolve_trigger_sound_name(
                cfg, entry, guild_sb_maps, default_sb_map, interaction.guild.id
            )
            label = f"{display} -> {sound_name}"
            if q in label.lower() or q in tkey.lower():
                choices.append(app_commands.Choice(name=label[:100], value=tkey[:100]))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_other_guilds(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        q = current.lower()
        choices = []
        for g in self.bot.guilds:
            if g.id == interaction.guild.id:
                continue
            if g.get_member(interaction.user.id) is None:
                continue
            g_cfg = self.store.get_guild(g.id)
            trig_count = len(g_cfg.get("triggers", {}))
            label = f"{g.name} (트리거 {trig_count}개)"
            if q in label.lower() or q in str(g.id):
                choices.append(app_commands.Choice(name=label[:100], value=str(g.id)))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_source_guild_triggers(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        raw_gid = getattr(interaction.namespace, "원본서버", None)
        if not raw_gid or not str(raw_gid).isdigit():
            return []
        src_guild = self.bot.get_guild(int(raw_gid))
        if src_guild is None or src_guild.id == interaction.guild.id:
            return []
        if src_guild.get_member(interaction.user.id) is None:
            return []

        src_cfg = self.store.get_guild(src_guild.id)
        triggers = src_cfg.get("triggers", {})
        if not triggers:
            return []

        guild_sb_maps = {
            gid: {str(s.id): s.name for s in cached[1]}
            for gid, cached in self._guild_sb_cache.items()
        }
        default_sb_map = {str(s.id): s.name for s in self._default_sb_cache[1]} if self._default_sb_cache else {}

        q = current.lower()
        choices: list[app_commands.Choice[str]] = []
        for tkey, entry in triggers.items():
            display = self._resolve_trigger_display(tkey, entry)
            sound_name = self._resolve_trigger_sound_name(
                src_cfg, entry, guild_sb_maps, default_sb_map, src_guild.id
            )
            label = f"{display} -> {sound_name}"
            if q in label.lower() or q in tkey.lower():
                choices.append(app_commands.Choice(name=label[:100], value=tkey[:100]))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_other_guilds_emojis(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        q = current.lower()
        choices = []
        for g in self.bot.guilds:
            if g.id == interaction.guild.id:
                continue
            if g.get_member(interaction.user.id) is None:
                continue
            label = f"{g.name} (이모지 {len(g.emojis)}개)"
            if q in label.lower() or q in str(g.id):
                choices.append(app_commands.Choice(name=label[:100], value=str(g.id)))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_source_guild_emojis(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        raw_gid = getattr(interaction.namespace, "원본서버", None)
        if not raw_gid or not str(raw_gid).isdigit():
            return []
        src_guild = self.bot.get_guild(int(raw_gid))
        if src_guild is None or src_guild.id == interaction.guild.id:
            return []
        if src_guild.get_member(interaction.user.id) is None:
            return []

        q = current.lower()
        choices: list[app_commands.Choice[str]] = []
        for em in src_guild.emojis:
            prefix = "[GIF] " if em.animated else ""
            label = f"{prefix}:{em.name}:"
            if q in em.name.lower() or q in str(em.id):
                choices.append(app_commands.Choice(name=label[:100], value=str(em.id)))
            if len(choices) >= 25:
                break
        return choices

    # --- Custom Emoji Copy Helpers ---
    @staticmethod
    def _check_bot_emoji_create_ready(dst_guild: discord.Guild, animated: bool) -> None:
        """Verify bot expression permissions and remaining emoji slots in dst_guild."""
        me = dst_guild.me
        perms = me.guild_permissions if me else None
        if perms is None or not (perms.create_expressions or perms.manage_expressions):
            raise ValueError("봇에게 이 서버의 **표현 만들기** 또는 **표현 관리** 권한이 필요합니다.")

        same_kind_count = sum(1 for e in dst_guild.emojis if e.animated == animated)
        if same_kind_count >= dst_guild.emoji_limit:
            kind_label = "애니메이션" if animated else "일반"
            raise ValueError(
                f"이 서버의 {kind_label} 이모지 슬롯이 가득 찼습니다. ({same_kind_count}/{dst_guild.emoji_limit})"
            )

    async def _copy_custom_emoji_to_guild(
        self,
        dst_guild: discord.Guild,
        emoji_id: int,
        default_name: str,
        animated: bool,
        custom_name: Optional[str] = None,
        requested_by: Optional[discord.abc.User] = None,
    ) -> discord.Emoji:
        """Download an emoji (cached or via Discord CDN) and register it in dst_guild."""
        cached = self.bot.get_emoji(emoji_id)
        if cached is not None:
            animated = cached.animated
            if not custom_name:
                default_name = cached.name

        self._check_bot_emoji_create_ready(dst_guild, animated)
        target_name = validate_emoji_name(custom_name) if custom_name is not None else sanitize_emoji_name(default_name)

        # Fall back to Discord CDN when the source emoji is from a guild not in bot cache
        if cached is not None:
            try:
                image_bytes = await cached.read()
            except Exception as e:
                raise ValueError(f"원본 이모지 이미지를 불러오지 못했습니다: `{e}`")
        else:
            ext = "gif" if animated else "png"
            url = f"https://cdn.discordapp.com/emojis/{emoji_id}.{ext}?size=128&quality=lossless"
            headers = {"User-Agent": "Mozilla/5.0"}
            try:
                async with aiohttp.ClientSession(headers=headers) as session:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                        if resp.status != 200:
                            raise ValueError(f"이모지 이미지를 다운로드할 수 없습니다. (HTTP {resp.status})")
                        image_bytes = await resp.read()
            except ValueError:
                raise
            except Exception as e:
                raise ValueError(f"이모지 이미지 다운로드 중 오류가 발생했습니다: `{e}`")

        if len(image_bytes) > MAX_EMOJI_IMAGE_BYTES:
            if animated:
                raise ValueError("애니메이션 이모지 용량이 Discord 제한(256KB)을 초과해 복사할 수 없습니다.")
            image_bytes = await asyncio.to_thread(shrink_static_emoji_if_needed, image_bytes)

        reason = f"이모지가져오기 (요청자: {requested_by})" if requested_by else "이모지가져오기"
        try:
            return await dst_guild.create_custom_emoji(
                name=target_name,
                image=image_bytes,
                reason=reason,
            )
        except discord.Forbidden:
            raise ValueError("봇에게 이 서버의 **표현 만들기** 또는 **표현 관리** 권한이 없습니다.")
        except discord.HTTPException as e:
            raise ValueError(f"이모지 등록에 실패했습니다: `{e}`")

    # --- Voice & Channel Control Commands ---
    @app_commands.command(name="입장", description="봇을 현재 접속 중인 음성 채널로 입장시킵니다.")
    @app_commands.guild_only()
    async def cmd_join(self, interaction: discord.Interaction):
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("먼저 음성 채널에 접속해 주세요.", ephemeral=True)
            return
        channel = interaction.user.voice.channel
        perms = channel.permissions_for(interaction.guild.me)
        if not perms.connect or not perms.speak:
            await interaction.response.send_message("해당 음성 채널에 접속하거나 말할 권한이 없습니다.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.voice.connect_or_move(channel)
            await interaction.followup.send(f"🔊 **{channel.name}** 채널에 입장했습니다.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ 음성 채널 접속에 실패했습니다: `{e}`", ephemeral=True)

    @app_commands.command(name="퇴장", description="봇을 현재 음성 채널에서 내보냅니다.")
    @app_commands.guild_only()
    async def cmd_leave(self, interaction: discord.Interaction):
        left = await self.voice.disconnect_guild(interaction.guild)
        if left:
            await interaction.response.send_message("👋 음성 채널에서 퇴장했습니다.", ephemeral=True)
        else:
            await interaction.response.send_message("현재 봇이 음성 채널에 접속해 있지 않습니다.", ephemeral=True)

    @app_commands.command(name="자동입장", description="음성 채널 자동 입장 기능과 최소 인원 기준을 설정합니다.")
    @app_commands.describe(상태="자동 입장 켜기/끄기", 기준인원="자동 입장할 최소 인원 (기본 2명, 테스트 시 1명 가능)")
    @app_commands.guild_only()
    async def cmd_auto_join(
        self,
        interaction: discord.Interaction,
        상태: Literal["켜기", "끄기"],
        기준인원: Optional[app_commands.Range[int, 1, 20]] = None,
    ):
        cfg = self.store.get_guild(interaction.guild.id)
        cfg["guild_name"] = interaction.guild.name
        cfg["auto_join"] = (상태 == "켜기")
        if 기준인원 is not None:
            cfg["min_users"] = int(기준인원)
        await self.store.async_save_settings(interaction.guild.id)

        if cfg["auto_join"]:
            await self.voice.evaluate_guild_voice(interaction.guild)
        else:
            self.voice.cancel_join_timer(interaction.guild.id)

        await interaction.response.send_message(
            f"⚙️ 자동 입장이 **{상태}**로 설정되었습니다. (최소 인원: **{cfg['min_users']}명**)",
            ephemeral=True,
        )

    @app_commands.command(name="감지채널추가", description="이모지/스티커 사운드 트리거를 감지할 채팅방을 추가합니다.")
    @app_commands.describe(채널="추가할 채널 (생략 시 현재 채널)")
    @app_commands.guild_only()
    async def cmd_add_channel(
        self,
        interaction: discord.Interaction,
        채널: Optional[Union[discord.TextChannel, discord.VoiceChannel]] = None,
    ):
        target = 채널 or interaction.channel
        cfg = self.store.get_guild(interaction.guild.id)
        cfg["guild_name"] = interaction.guild.name
        allowed = cfg["allowed_channel_ids"]
        if target.id in allowed:
            await interaction.response.send_message(f"이미 감지 채널에 등록되어 있습니다: {target.mention}", ephemeral=True)
            return
        allowed.append(target.id)
        await self.store.async_save_settings(interaction.guild.id)
        await interaction.response.send_message(f"✅ 감지 채널을 추가했습니다: {target.mention}", ephemeral=True)

    @app_commands.command(name="감지채널제거", description="트리거 감지 대상에서 채팅방을 제거합니다.")
    @app_commands.describe(채널="제거할 채널 (생략 시 현재 채널)")
    @app_commands.guild_only()
    async def cmd_remove_channel(
        self,
        interaction: discord.Interaction,
        채널: Optional[Union[discord.TextChannel, discord.VoiceChannel]] = None,
    ):
        target = 채널 or interaction.channel
        cfg = self.store.get_guild(interaction.guild.id)
        allowed = cfg["allowed_channel_ids"]
        if target.id not in allowed:
            await interaction.response.send_message(f"등록되지 않은 채널입니다: {target.mention}", ephemeral=True)
            return
        allowed.remove(target.id)
        await self.store.async_save_settings(interaction.guild.id)
        await interaction.response.send_message(f"🗑️ 감지 채널에서 제거했습니다: {target.mention}", ephemeral=True)

    @app_commands.command(name="감지채널목록", description="사운드 이펙트 트리거를 감지 중인 채팅방 목록을 확인합니다.")
    @app_commands.guild_only()
    async def cmd_list_channels(self, interaction: discord.Interaction):
        cfg = self.store.get_guild(interaction.guild.id)
        allowed = cfg.get("allowed_channel_ids", [])
        if not allowed:
            await interaction.response.send_message(
                "등록된 감지 채널이 없습니다. `/감지채널추가`로 먼저 채널을 지정해 주세요.",
                ephemeral=True,
            )
            return
        lines = [f"• <#{cid}>" for cid in allowed]
        await interaction.response.send_message("📡 **감지 중인 채팅방 목록**\n" + "\n".join(lines), ephemeral=True)

    # --- Volume, Cooldown & Sound Management Commands ---
    @app_commands.command(name="볼륨", description="커스텀 사운드의 글로벌 볼륨 또는 특정 사운드의 개별 볼륨(덮어쓰기)을 설정합니다.")
    @app_commands.describe(
        퍼센트="재생 볼륨 퍼센트 (0~200%, 사운드 지정 후 생략 시 글로벌 볼륨 따르기로 초기화)",
        사운드="개별 덮어쓰기할 커스텀 사운드 (생략 시 전체 글로벌 볼륨 조절)",
    )
    @app_commands.autocomplete(사운드=_ac_custom_sounds)
    @app_commands.guild_only()
    async def cmd_volume(
        self,
        interaction: discord.Interaction,
        퍼센트: Optional[app_commands.Range[int, 0, 200]] = None,
        사운드: Optional[str] = None,
    ):
        cfg = self.store.get_guild(interaction.guild.id)
        global_pct = int(round(cfg.get("global_volume", DEFAULT_GLOBAL_VOLUME) * 100))

        if 퍼센트 is None and 사운드 is None:
            await interaction.response.send_message(
                f"🔊 현재 커스텀 사운드 글로벌 볼륨은 **{global_pct}%**입니다.\n"
                "• 전체 조절: `/볼륨 퍼센트:20`\n"
                "• 개별 덮어쓰기: `/볼륨 퍼센트:5 사운드:<이름>`\n"
                "• 개별 해제(글로벌 따르기): `/볼륨 사운드:<이름>`",
                ephemeral=True,
            )
            return

        if 사운드 is None:
            cfg["guild_name"] = interaction.guild.name
            cfg["global_volume"] = round(퍼센트 / 100.0, 2)
            await self.store.async_save_settings(interaction.guild.id)
            await interaction.response.send_message(
                f"🔊 커스텀 사운드 글로벌 볼륨이 **{퍼센트}%**로 설정되었습니다.\n"
                "(개별 볼륨이 지정된 사운드는 기존 개별 볼륨을 유지하며, 네이티브 사운드보드는 Discord 자체 볼륨을 따릅니다.)",
                ephemeral=True,
            )
            return

        custom_sounds = cfg["custom_sounds"]
        target_id = 사운드 if 사운드 in custom_sounds else None
        if target_id is None:
            lowered = 사운드.strip().lower()
            target_id = next((sid for sid, m in custom_sounds.items() if m["name"].lower() == lowered), None)

        if target_id is None:
            await interaction.response.send_message("❌ 해당 이름의 커스텀 사운드를 찾을 수 없습니다.", ephemeral=True)
            return

        meta = custom_sounds[target_id]
        if 퍼센트 is None:
            meta["volume"] = None
            await self.store.async_save_sounds(interaction.guild.id)
            await interaction.response.send_message(
                f"🔄 커스텀 사운드 **{meta['name']}**의 개별 볼륨을 해제했습니다. 이제 글로벌 볼륨(**{global_pct}%**)을 따릅니다.",
                ephemeral=True,
            )
            return

        meta["volume"] = round(퍼센트 / 100.0, 2)
        await self.store.async_save_sounds(interaction.guild.id)
        await interaction.response.send_message(
            f"🔊 커스텀 사운드 **{meta['name']}**의 개별 볼륨이 **{퍼센트}%**로 설정되었습니다.\n"
            f"(글로벌 볼륨 {global_pct}%와 무관하게 {퍼센트}%로 재생되며, 해제하려면 `퍼센트`를 비우고 실행하세요.)",
            ephemeral=True,
        )

    @app_commands.command(name="쿨다운", description="유저별 사운드 트리거 개인 쿨다운을 설정합니다. (0.1~60초)")
    @app_commands.describe(초="개인 쿨다운 시간(초, 최소 0.1초 ~ 최대 60초, 기본 3초)")
    @app_commands.guild_only()
    async def cmd_cooldown(
        self,
        interaction: discord.Interaction,
        초: app_commands.Range[float, 0.1, 60.0],
    ):
        val = round(float(초), 2)
        cfg = self.store.get_guild(interaction.guild.id)
        cfg["guild_name"] = interaction.guild.name
        cfg["cooldown_sec"] = val
        await self.store.async_save_settings(interaction.guild.id)
        await interaction.response.send_message(
            f"⏱️ 개인 사운드 트리거 쿨다운이 **{val}초**로 설정되었습니다.",
            ephemeral=True,
        )

    @app_commands.command(name="사운드업로드", description="커스텀 사운드 파일을 업로드하고 음량을 노말라이즈해 등록합니다.")
    @app_commands.describe(이름="사운드 이름 (최대 30자)", 파일="오디오 파일 (mp3, wav, ogg, m4a, webm / 최대 5MB)")
    @app_commands.guild_only()
    async def cmd_upload_sound(
        self,
        interaction: discord.Interaction,
        이름: str,
        파일: discord.Attachment,
    ):
        clean_name = 이름.strip()
        if not clean_name or len(clean_name) > MAX_SOUND_NAME_LEN:
            await interaction.response.send_message(
                f"❌ 사운드 이름은 공백 제외 1~{MAX_SOUND_NAME_LEN}자 사이여야 합니다.",
                ephemeral=True,
            )
            return

        cfg = self.store.get_guild(interaction.guild.id)
        if len(cfg["custom_sounds"]) >= MAX_SOUNDS_PER_GUILD:
            await interaction.response.send_message(
                f"❌ 서버당 커스텀 사운드는 최대 {MAX_SOUNDS_PER_GUILD}개까지 등록할 수 있습니다.",
                ephemeral=True,
            )
            return

        if any(meta["name"].lower() == clean_name.lower() for meta in cfg["custom_sounds"].values()):
            await interaction.response.send_message(f"❌ 이미 같은 이름의 사운드(`{clean_name}`)가 있습니다.", ephemeral=True)
            return

        _, ext = os.path.splitext(파일.filename or "")
        ext = ext.lower()
        if ext not in ALLOWED_AUDIO_EXTS:
            await interaction.response.send_message(
                f"❌ 지원하지 않는 형식입니다. 허용 확장자: {', '.join(sorted(ALLOWED_AUDIO_EXTS))}",
                ephemeral=True,
            )
            return

        if 파일.size > MAX_UPLOAD_BYTES:
            await interaction.response.send_message("❌ 파일 크기는 최대 5MB까지만 업로드할 수 있습니다.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            raw_bytes = await 파일.read()
            if len(raw_bytes) > MAX_UPLOAD_BYTES:
                await interaction.followup.send("❌ 파일 크기는 최대 5MB까지만 업로드할 수 있습니다.", ephemeral=True)
                return

            sound_id = uuid.uuid4().hex[:12]
            rel_path = self.store.sound_relpath(sound_id)
            out_pcm_path = self.store.resolve_sound_path(interaction.guild.id, rel_path)
            duration_sec = await convert_and_normalize_to_pcm(raw_bytes, ext, out_pcm_path)

            cfg["custom_sounds"][sound_id] = {
                "name": clean_name,
                "file": rel_path,
                "duration_sec": duration_sec,
                "volume": None,
                "uploaded_by": interaction.user.id,
            }
            await self.store.async_save_sounds(interaction.guild.id)
            await interaction.followup.send(
                f"✅ 커스텀 사운드 **{clean_name}**을(를) 노말라이즈(-16 LUFS)하여 등록했습니다. (길이: {duration_sec}초)",
                ephemeral=True,
            )
        except Exception as e:
            await interaction.followup.send(f"❌ 사운드 업로드에 실패했습니다: `{e}`", ephemeral=True)

    @app_commands.command(name="사운드삭제", description="등록된 커스텀 사운드를 삭제합니다.")
    @app_commands.describe(이름="삭제할 커스텀 사운드")
    @app_commands.autocomplete(이름=_ac_custom_sounds)
    @app_commands.guild_only()
    async def cmd_delete_sound(self, interaction: discord.Interaction, 이름: str):
        cfg = self.store.get_guild(interaction.guild.id)
        custom_sounds = cfg["custom_sounds"]

        target_id = 이름 if 이름 in custom_sounds else None
        if target_id is None:
            lowered = 이름.strip().lower()
            target_id = next((sid for sid, m in custom_sounds.items() if m["name"].lower() == lowered), None)

        if target_id is None:
            await interaction.response.send_message("❌ 해당 이름의 커스텀 사운드를 찾을 수 없습니다.", ephemeral=True)
            return

        meta = custom_sounds.pop(target_id)
        pcm_path = self.store.resolve_sound_path(interaction.guild.id, meta["file"])
        self.pcm_cache.invalidate(pcm_path)
        if os.path.exists(pcm_path):
            try:
                await asyncio.to_thread(os.remove, pcm_path)
            except OSError as e:
                print(f"[SoundFX] Failed removing {pcm_path}: {e}", flush=True)

        removed_triggers = [
            tkey
            for tkey, entry in list(cfg["triggers"].items())
            if entry.get("sound_type") == "custom" and entry.get("sound_id") == target_id
        ]
        for tkey in removed_triggers:
            del cfg["triggers"][tkey]

        await self.store.async_save_sounds(interaction.guild.id)
        if removed_triggers:
            await self.store.async_save_triggers(interaction.guild.id)

        extra = f" (연결된 트리거 {len(removed_triggers)}개도 함께 삭제됨)" if removed_triggers else ""
        await interaction.response.send_message(
            f"🗑️ 커스텀 사운드 **{meta['name']}**을(를) 삭제했습니다.{extra}",
            ephemeral=True,
        )

    @app_commands.command(name="사운드목록", description="사용 가능한 커스텀 사운드와 디스코드 사운드보드 목록을 확인합니다.")
    @app_commands.guild_only()
    async def cmd_list_sounds(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        cfg = self.store.get_guild(interaction.guild.id)
        custom_sounds = cfg["custom_sounds"]
        guild_sb = await self._get_guild_soundboard_sounds(interaction.guild)
        default_sb = await self._get_default_soundboard_sounds()

        messages = _format_sound_list_messages(
            custom_sounds=custom_sounds,
            global_volume=cfg.get("global_volume", DEFAULT_GLOBAL_VOLUME),
            guild_sb_names=[s.name for s in guild_sb],
            default_sb_names=[s.name for s in default_sb],
        )
        for msg in messages:
            await interaction.followup.send(msg, ephemeral=True)

    # --- Trigger & Cross-Guild Import Commands ---
    @app_commands.command(name="이모지트리거등록", description="단독 이모지 1개와 재생할 사운드를 연결합니다.")
    @app_commands.describe(이모지="등록할 단독 이모지 1개", 사운드="재생할 사운드")
    @app_commands.autocomplete(사운드=_ac_all_sounds)
    @app_commands.guild_only()
    async def cmd_register_emoji_trigger(
        self,
        interaction: discord.Interaction,
        이모지: str,
        사운드: str,
    ):
        parsed = parse_standalone_emoji(이모지)
        if parsed is None:
            await interaction.response.send_message(
                "❌ 이모지 칸에는 **단독 이모지 1개**만 입력해 주세요.",
                ephemeral=True,
            )
            return

        resolved = await self._resolve_sound_selection(interaction.guild, 사운드)
        if resolved is None:
            await interaction.response.send_message(
                "❌ 선택한 사운드를 찾을 수 없습니다. 자동완성 목록에서 선택해 주세요.",
                ephemeral=True,
            )
            return

        trigger_key, display = parsed
        cfg = self.store.get_guild(interaction.guild.id)
        cfg["triggers"][trigger_key] = {
            "display": display,
            **resolved,
        }
        await self.store.async_save_triggers(interaction.guild.id)
        await interaction.response.send_message(
            f"✅ 이모지 트리거 등록 완료: {display} → **{resolved['sound_name']}**",
            ephemeral=True,
        )

    @app_commands.command(name="스티커트리거등록", description="스티커 1개와 재생할 사운드를 연결합니다. (60초 대기)")
    @app_commands.describe(사운드="재생할 사운드")
    @app_commands.autocomplete(사운드=_ac_all_sounds)
    @app_commands.guild_only()
    async def cmd_register_sticker_trigger(self, interaction: discord.Interaction, 사운드: str):
        key = (interaction.guild.id, interaction.user.id)
        if key in self._pending_sticker_users:
            await interaction.response.send_message(
                "이미 스티커 등록 대기 중입니다. 먼저 기존 대기를 완료하거나 취소해 주세요.",
                ephemeral=True,
            )
            return

        resolved = await self._resolve_sound_selection(interaction.guild, 사운드)
        if resolved is None:
            await interaction.response.send_message(
                "❌ 선택한 사운드를 찾을 수 없습니다. 자동완성 목록에서 선택해 주세요.",
                ephemeral=True,
            )
            return

        cancel_event = asyncio.Event()
        view = CancelStickerView(interaction.user.id, cancel_event, timeout=STICKER_WAIT_TIMEOUT_SEC)
        self._pending_sticker_users.add(key)

        await interaction.response.send_message(
            f"🏷️ **{STICKER_WAIT_TIMEOUT_SEC}초 안에** 등록할 **스티커 1개**를 이 채널에 보내주세요.\n"
            f"(연결될 사운드: **{resolved['sound_name']}**)",
            view=view,
            ephemeral=True,
        )

        def _check(msg: discord.Message) -> bool:
            return (
                msg.guild is not None
                and msg.guild.id == interaction.guild.id
                and msg.channel.id == interaction.channel.id
                and msg.author.id == interaction.user.id
                and not msg.author.bot
            )

        wait_msg_task = asyncio.create_task(self.bot.wait_for("message", check=_check))
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {wait_msg_task, cancel_task},
                timeout=STICKER_WAIT_TIMEOUT_SEC,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()

            if cancel_task in done:
                return

            if wait_msg_task in done:
                msg = wait_msg_task.result()
                parsed = parse_message_trigger(msg.content, list(msg.stickers), list(msg.attachments))
                if parsed is None or not parsed[0].startswith("sticker:"):
                    await interaction.edit_original_response(
                        content="❌ 텍스트나 첨부파일 없이 **스티커 1개만** 보내야 등록됩니다. 다시 시도해 주세요.",
                        view=None,
                    )
                    return

                trigger_key, display = parsed
                cfg = self.store.get_guild(interaction.guild.id)
                cfg["triggers"][trigger_key] = {
                    "display": display,
                    **resolved,
                }
                await self.store.async_save_triggers(interaction.guild.id)
                await interaction.edit_original_response(
                    content=f"✅ 스티커 트리거 등록 완료: **{display}** → **{resolved['sound_name']}**",
                    view=None,
                )
                return

            await interaction.edit_original_response(
                content=f"⏰ {STICKER_WAIT_TIMEOUT_SEC}초가 지나 스티커 트리거 등록이 취소되었습니다.",
                view=None,
            )
        finally:
            self._pending_sticker_users.discard(key)
            view.stop()
            for t in (wait_msg_task, cancel_task):
                if not t.done():
                    t.cancel()

    @app_commands.command(name="트리거삭제", description="등록된 이모지/스티커 트리거를 삭제합니다.")
    @app_commands.describe(트리거="삭제할 트리거")
    @app_commands.autocomplete(트리거=_ac_triggers)
    @app_commands.guild_only()
    async def cmd_delete_trigger(self, interaction: discord.Interaction, 트리거: str):
        cfg = self.store.get_guild(interaction.guild.id)
        triggers = cfg["triggers"]
        if 트리거 not in triggers:
            await interaction.response.send_message("❌ 등록된 트리거를 찾을 수 없습니다.", ephemeral=True)
            return
        removed = triggers.pop(트리거)
        display = self._resolve_trigger_display(트리거, removed)
        await self.store.async_save_triggers(interaction.guild.id)
        await interaction.response.send_message(
            f"🗑️ 트리거를 삭제했습니다: {display}",
            ephemeral=True,
        )

    @app_commands.command(name="트리거목록", description="현재 서버의 사운드 이펙트 설정과 등록된 트리거 목록을 확인합니다.")
    @app_commands.guild_only()
    async def cmd_list_triggers(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        cfg = self.store.get_guild(interaction.guild.id)
        vol_pct = int(round(cfg.get("global_volume", DEFAULT_GLOBAL_VOLUME) * 100))
        auto_str = "켜짐" if cfg.get("auto_join", True) else "꺼짐"
        min_users = cfg.get("min_users", DEFAULT_AUTO_JOIN_MIN_USERS)
        allowed = cfg.get("allowed_channel_ids", [])
        channels_str = ", ".join(f"<#{cid}>" for cid in allowed) if allowed else "없음 (`/감지채널추가` 필요)"

        header = (
            f"🎛️ **사운드 이펙트 설정**\n"
            f"• 자동 입장: **{auto_str}** (최소 {min_users}명)\n"
            f"• 커스텀 볼륨: **{vol_pct}%** / 개인 쿨다운: **{cfg.get('cooldown_sec', DEFAULT_COOLDOWN_SEC)}초**\n"
            f"• 감지 채팅방: {channels_str}\n"
        )

        triggers = cfg.get("triggers", {})
        if not triggers:
            await interaction.followup.send(header + "\n등록된 트리거가 없습니다.", ephemeral=True)
            return

        ref_guild_ids = {
            int(e.get("source_guild_id") or interaction.guild.id)
            for e in triggers.values()
            if e.get("sound_type") == "native" and not e.get("is_default")
        }
        has_default_native = any(
            e.get("sound_type") == "native" and e.get("is_default") for e in triggers.values()
        )
        guild_sb_maps: dict[int, dict[str, str]] = {}
        for gid in ref_guild_ids:
            g_obj = self.bot.get_guild(gid)
            if g_obj is not None:
                guild_sb_maps[gid] = {
                    str(s.id): s.name for s in await self._get_guild_soundboard_sounds(g_obj)
                }

        default_sb_map = (
            {str(s.id): s.name for s in await self._get_default_soundboard_sounds()}
            if has_default_native
            else {}
        )

        lines = []
        for tkey, entry in triggers.items():
            sound_type = entry.get("sound_type")
            if sound_type == "native":
                src_gid = entry.get("source_guild_id")
                if not entry.get("is_default") and src_gid and int(src_gid) != interaction.guild.id:
                    kind = "외부 네이티브"
                else:
                    kind = "네이티브"
            else:
                kind = "커스텀"
            display = self._resolve_trigger_display(tkey, entry)
            sound_name = self._resolve_trigger_sound_name(
                cfg, entry, guild_sb_maps, default_sb_map, interaction.guild.id
            )
            vol_note = ""
            if sound_type == "custom":
                meta = cfg.get("custom_sounds", {}).get(str(entry.get("sound_id", "")))
                if meta and meta.get("volume") is not None:
                    ind_pct = int(round(meta["volume"] * 100))
                    vol_note = f", 개별 {ind_pct}%"
            lines.append(f"• {display} → **{sound_name}** (`{kind}`{vol_note})")

        title_reserve = 64
        cont_limit = 1900 - title_reserve
        header_sent = False
        if len(header) > 1400:
            await interaction.followup.send(header, ephemeral=True)
            header_sent = True
            first_limit = cont_limit
        else:
            first_limit = max(300, 1900 - len(header) - title_reserve)

        chunks = _split_lines_for_messages(lines, first_limit, cont_limit)
        total_parts = len(chunks)

        if total_parts == 1 and not header_sent:
            msg = header + f"\n**🔔 등록된 트리거 ({len(triggers)})**\n" + "\n".join(chunks[0])
            await interaction.followup.send(msg, ephemeral=True)
            return

        for idx, chunk in enumerate(chunks, start=1):
            prefix = (header + "\n") if (idx == 1 and not header_sent) else ""
            title = f"**🔔 등록된 트리거 (총 {len(triggers)}개 · {idx}/{total_parts})**\n"
            part_msg = prefix + title + "\n".join(chunk)
            await interaction.followup.send(part_msg, ephemeral=True)

    @app_commands.command(name="이모지가져오기", description="다른 서버의 커스텀 이모지를 현재 서버에 복사해 등록합니다.")
    @app_commands.describe(
        이모지="복사할 커스텀 이모지 직접 붙여넣기 (직접 입력 시 원본서버/서버이모지 비우기)",
        원본서버="봇과 함께 속한 다른 서버에서 고르기",
        서버이모지="선택한 원본 서버에서 가져올 이모지",
        이름="현재 서버에 등록할 새 이름 (영문·숫자·_ 2~32자, 생략 시 원본 이름 사용)",
    )
    @app_commands.autocomplete(원본서버=_ac_other_guilds_emojis, 서버이모지=_ac_source_guild_emojis)
    @app_commands.guild_only()
    async def cmd_import_emoji(
        self,
        interaction: discord.Interaction,
        이모지: Optional[str] = None,
        원본서버: Optional[str] = None,
        서버이모지: Optional[str] = None,
        이름: Optional[str] = None,
    ):
        has_direct = 이모지 is not None
        has_guild_pick = (원본서버 is not None or 서버이모지 is not None)

        if has_direct and has_guild_pick:
            await interaction.response.send_message(
                "❌ `이모지` 직접 입력과 `원본서버`/`서버이모지` 선택 중 **한 가지 방식만** 사용해 주세요.",
                ephemeral=True,
            )
            return

        if not has_direct and not has_guild_pick:
            await interaction.response.send_message(
                "❌ 복사할 `이모지`를 직접 입력하거나, `원본서버`와 `서버이모지`를 선택해 주세요.",
                ephemeral=True,
            )
            return

        if 이름 is not None:
            try:
                validate_emoji_name(이름)
            except ValueError as e:
                await interaction.response.send_message(f"❌ {e}", ephemeral=True)
                return

        if has_direct:
            parsed = parse_custom_emoji(이모지 or "")
            if parsed is None:
                await interaction.response.send_message(
                    "❌ 기본 유니코드 이모지는 복사할 수 없습니다. **커스텀 이모지 1개**만 입력해 주세요.",
                    ephemeral=True,
                )
                return
            src_emoji_id, src_emoji_name, src_animated = parsed
            if any(e.id == src_emoji_id for e in interaction.guild.emojis):
                await interaction.response.send_message(
                    "⚠️ 이미 이 서버에 등록되어 있는 이모지입니다.",
                    ephemeral=True,
                )
                return
        else:
            if not 원본서버 or not 서버이모지:
                await interaction.response.send_message(
                    "❌ 서버에서 가져오려면 `원본서버`와 `서버이모지`를 모두 선택해 주세요.",
                    ephemeral=True,
                )
                return
            if not 원본서버.isdigit():
                await interaction.response.send_message(
                    "❌ `원본서버`를 자동완성 목록에서 선택해 주세요.",
                    ephemeral=True,
                )
                return
            src_guild = self.bot.get_guild(int(원본서버))
            if src_guild is None or src_guild.id == interaction.guild.id:
                await interaction.response.send_message(
                    "❌ 선택한 다른 서버를 찾을 수 없습니다.",
                    ephemeral=True,
                )
                return
            if src_guild.get_member(interaction.user.id) is None:
                await interaction.response.send_message(
                    "❌ 본인이 실제로 속해 있는 서버에서만 이모지를 가져올 수 있습니다.",
                    ephemeral=True,
                )
                return

            target_em = None
            if 서버이모지.isdigit():
                target_em = discord.utils.get(src_guild.emojis, id=int(서버이모지))
            if target_em is None:
                lowered = 서버이모지.strip().strip(":").lower()
                target_em = next((e for e in src_guild.emojis if e.name.lower() == lowered), None)
            if target_em is None:
                await interaction.response.send_message(
                    "❌ 선택한 서버에서 해당 이모지를 찾을 수 없습니다.",
                    ephemeral=True,
                )
                return

            src_emoji_id = target_em.id
            src_emoji_name = target_em.name
            src_animated = target_em.animated

        try:
            self._check_bot_emoji_create_ready(interaction.guild, src_animated)
        except ValueError as e:
            await interaction.response.send_message(f"❌ {e}", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            created = await self._copy_custom_emoji_to_guild(
                dst_guild=interaction.guild,
                emoji_id=src_emoji_id,
                default_name=src_emoji_name,
                animated=src_animated,
                custom_name=이름,
                requested_by=interaction.user,
            )
            await interaction.followup.send(
                f"✅ 이모지를 현재 서버에 등록했습니다: {created} (`:{created.name}:`)",
                ephemeral=True,
            )
        except ValueError as e:
            await interaction.followup.send(f"❌ 이모지 등록 실패: {e}", ephemeral=True)

    @app_commands.command(name="트리거가져오기", description="내가 속한 다른 서버의 트리거 1개를 현재 서버로 개별 복사해 옵니다.")
    @app_commands.describe(
        원본서버="가져올 원본 서버",
        트리거="가져올 트리거 1개 선택",
        새이모지="현재 서버에 등록할 새 단독 이모지 (선택)",
        새사운드이름="복사할 커스텀 사운드의 새 이름 (최대 30자, 선택)",
        덮어쓰기="현재 서버에 같은 이모지/스티커가 있을 때 덮어쓸지 여부",
        이모지카피="원본 커스텀 이모지도 현재 서버 이모지로 복사 등록할지 여부",
        새이모지이름="이모지카피 시 사용할 새 이름 (영문·숫자·_ 2~32자, 선택)",
    )
    @app_commands.autocomplete(원본서버=_ac_other_guilds, 트리거=_ac_source_guild_triggers)
    @app_commands.guild_only()
    async def cmd_import_trigger(
        self,
        interaction: discord.Interaction,
        원본서버: str,
        트리거: str,
        새이모지: Optional[str] = None,
        새사운드이름: Optional[str] = None,
        덮어쓰기: Literal["아니오", "예"] = "아니오",
        이모지카피: Literal["아니오", "예"] = "아니오",
        새이모지이름: Optional[str] = None,
    ):
        if not 원본서버.isdigit():
            await interaction.response.send_message(
                "❌ 원본 서버를 자동완성 목록에서 선택해 주세요.",
                ephemeral=True,
            )
            return

        src_guild = self.bot.get_guild(int(원본서버))
        if src_guild is None or src_guild.id == interaction.guild.id:
            await interaction.response.send_message(
                "❌ 선택한 다른 서버를 찾을 수 없습니다.",
                ephemeral=True,
            )
            return

        if src_guild.get_member(interaction.user.id) is None:
            await interaction.response.send_message(
                "❌ 본인이 실제로 속해 있는 서버에서만 트리거를 가져올 수 있습니다.",
                ephemeral=True,
            )
            return

        src_cfg = self.store.get_guild(src_guild.id)
        src_triggers = src_cfg.get("triggers", {})
        resolved_tkey, resolve_err = self._resolve_source_trigger_key(src_cfg, 트리거)
        if resolve_err or resolved_tkey is None:
            await interaction.response.send_message(resolve_err, ephemeral=True)
            return

        dst_cfg = self.store.get_guild(interaction.guild.id)
        src_entry = src_triggers[resolved_tkey]

        if 새이모지이름 is not None and 이모지카피 != "예":
            await interaction.response.send_message(
                "❌ `새이모지이름`은 `이모지카피:예`를 선택했을 때만 사용할 수 있습니다.",
                ephemeral=True,
            )
            return

        if 새사운드이름 is not None and src_entry.get("sound_type") != "custom":
            await interaction.response.send_message(
                "❌ `새사운드이름` 옵션은 커스텀 사운드 트리거에만 사용할 수 있습니다.",
                ephemeral=True,
            )
            return

        copy_emoji_info: Optional[tuple[int, str, bool]] = None
        pre_emoji_note = ""
        if 이모지카피 == "예":
            if 새이모지 is not None:
                await interaction.response.send_message(
                    "❌ `이모지카피:예`와 `새이모지`는 동시에 사용할 수 없습니다.",
                    ephemeral=True,
                )
                return
            if resolved_tkey.startswith("unicode_emoji:"):
                dst_tkey = resolved_tkey
                dst_display = self._resolve_trigger_display(resolved_tkey, src_entry)
                pre_emoji_note = "\nℹ️ 기본 이모지는 모든 서버에서 바로 사용할 수 있어 별도 이모지 복사 없이 트리거만 등록했습니다."
                if dst_tkey in dst_cfg["triggers"] and 덮어쓰기 == "아니오":
                    await interaction.response.send_message(
                        f"⚠️ 현재 서버에 이미 {dst_display} 트리거가 있습니다. 덮어쓰려면 `덮어쓰기:예`를 선택해 주세요.",
                        ephemeral=True,
                    )
                    return
            elif not resolved_tkey.startswith("custom_emoji:"):
                await interaction.response.send_message(
                    "❌ 스티커 트리거는 서버 이모지로 복사할 수 없습니다. 스티커 트리거만 가져오려면 `이모지카피:아니오`를 선택해 주세요.",
                    ephemeral=True,
                )
                return
            else:
                if 새이모지이름 is not None:
                    try:
                        validate_emoji_name(새이모지이름)
                    except ValueError as e:
                        await interaction.response.send_message(f"❌ {e}", ephemeral=True)
                        return

                parsed_disp = parse_custom_emoji(src_entry.get("display", ""))
                try:
                    src_eid = int(resolved_tkey.split(":", 1)[1])
                except ValueError:
                    src_eid = parsed_disp[0] if parsed_disp else 0
                cached_em = self.bot.get_emoji(src_eid)
                if cached_em is not None:
                    copy_emoji_info = (cached_em.id, cached_em.name, cached_em.animated)
                elif parsed_disp is not None:
                    copy_emoji_info = parsed_disp
                else:
                    copy_emoji_info = (src_eid, "emoji", False)

                try:
                    self._check_bot_emoji_create_ready(interaction.guild, copy_emoji_info[2])
                except ValueError as e:
                    await interaction.response.send_message(f"❌ {e}", ephemeral=True)
                    return
        else:
            if 새이모지 is not None:
                parsed_emoji = parse_standalone_emoji(새이모지)
                if parsed_emoji is None:
                    await interaction.response.send_message(
                        "❌ `새이모지` 칸에는 **단독 이모지 1개**만 입력해 주세요.",
                        ephemeral=True,
                    )
                    return
                dst_tkey, dst_display = parsed_emoji
            else:
                dst_tkey = resolved_tkey
                dst_display = self._resolve_trigger_display(resolved_tkey, src_entry)

            if dst_tkey in dst_cfg["triggers"] and 덮어쓰기 == "아니오":
                await interaction.response.send_message(
                    f"⚠️ 현재 서버에 이미 {dst_display} 트리거가 있습니다. 덮어쓰려면 `덮어쓰기:예`를 선택해 주세요.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer(ephemeral=True)
        try:
            emoji_note = pre_emoji_note
            if copy_emoji_info is not None:
                created_em = await self._copy_custom_emoji_to_guild(
                    dst_guild=interaction.guild,
                    emoji_id=copy_emoji_info[0],
                    default_name=copy_emoji_info[1],
                    animated=copy_emoji_info[2],
                    custom_name=새이모지이름,
                    requested_by=interaction.user,
                )
                dst_tkey = f"custom_emoji:{created_em.id}"
                dst_display = str(created_em)
                emoji_note = f"\n🎨 이모지도 현재 서버에 복사했습니다: {created_em} (`:{created_em.name}:`)"

            if src_entry.get("sound_type") == "custom":
                dst_sid, dst_sname = await asyncio.to_thread(
                    self.store.copy_custom_sound,
                    src_guild.id,
                    str(src_entry["sound_id"]),
                    interaction.guild.id,
                    interaction.user.id,
                    새사운드이름,
                )
                new_entry = {
                    "display": dst_display,
                    "sound_type": "custom",
                    "sound_id": dst_sid,
                    "sound_name": dst_sname,
                }
                note = ""
                await self.store.async_save_sounds(interaction.guild.id)
            else:
                is_default = bool(src_entry.get("is_default", False))
                new_entry = {
                    "display": dst_display,
                    "sound_type": "native",
                    "sound_id": str(src_entry["sound_id"]),
                    "sound_name": src_entry.get("sound_name", "?"),
                    "is_default": is_default,
                }
                if not is_default:
                    new_entry["source_guild_id"] = int(src_entry.get("source_guild_id") or src_guild.id)
                note = (
                    "\nℹ️ 타 서버 네이티브 사운드는 이 서버 음성 채널에서 봇의 **외부 사운드 사용(USE_EXTERNAL_SOUNDS)** 권한이 필요합니다."
                    if not is_default
                    else ""
                )

            dst_cfg["triggers"][dst_tkey] = new_entry
            await self.store.async_save_triggers(interaction.guild.id)
            await interaction.followup.send(
                f"✅ **{src_guild.name}**에서 트리거를 가져왔습니다: {dst_display} → **{new_entry['sound_name']}**{emoji_note}{note}",
                ephemeral=True,
            )
        except ValueError as e:
            await interaction.followup.send(f"❌ 가져오기 실패: {e}", ephemeral=True)
