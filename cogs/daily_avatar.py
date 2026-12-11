"""Daily Blue Archive bot avatar, banner, and custom status rotation via SchaleDB."""

import asyncio
import datetime
import io
import json
import os
import secrets
import time
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image

KST = ZoneInfo("Asia/Seoul")
STUDENTS_JSON_URL = "https://schaledb.com/data/kr/students.min.json"
ICON_URL_TEMPLATE = "https://schaledb.com/images/student/icon/{student_id}.webp"
BANNER_URL_TEMPLATE = "https://schaledb.com/images/background/{bg_name}.jpg"
BANNER_SIZE = (600, 240)
HISTORY_WINDOW = 60
MIN_RECENT_WEIGHT = 0.02
MANUAL_CHANGE_COOLDOWN_SEC = 900  # 15 minutes
MAX_FETCH_RETRIES = 3

_SYS_RNG = secrets.SystemRandom()


def clean_status_text(raw: str) -> str:
    """Collapse newlines/whitespace and clamp to Discord's 128-char CustomActivity limit."""
    collapsed = " ".join((raw or "").split())
    if len(collapsed) > 128:
        return collapsed[:125] + "..."
    return collapsed


def select_weighted_student(
    students: list[dict],
    recent_history: list[int],
    exclude_ids: Optional[set[int]] = None,
) -> dict:
    """Pick a student using OS-entropy CSPRNG with quadratic weight decay for recent picks."""
    candidates = [s for s in students if clean_status_text(s.get("CharacterSSRNew", ""))]
    if not candidates:
        raise RuntimeError("CharacterSSRNew가 있는 학생 데이터를 찾지 못했습니다.")

    excluded = set(exclude_ids or ())
    if recent_history:
        excluded.add(int(recent_history[-1]))

    if excluded and len(candidates) > 1:
        filtered = [s for s in candidates if int(s["Id"]) not in excluded]
        if filtered:
            candidates = filtered

    window = recent_history[-HISTORY_WINDOW:]
    recent_ago: dict[int, int] = {}
    total_hist = len(window)
    for idx, sid in enumerate(window):
        recent_ago[int(sid)] = total_hist - idx

    # Apply quadratic weight decay over HISTORY_WINDOW so recent picks stay rare without permanent exclusion
    weights: list[float] = []
    for s in candidates:
        sid = int(s["Id"])
        ago = recent_ago.get(sid)
        if ago is not None:
            ratio = min(1.0, ago / HISTORY_WINDOW)
            weight = MIN_RECENT_WEIGHT + (1.0 - MIN_RECENT_WEIGHT) * (ratio ** 2)
        else:
            weight = 1.0
        weights.append(weight)

    total_weight = sum(weights)
    if total_weight <= 0:
        return _SYS_RNG.choice(candidates)

    target = _SYS_RNG.uniform(0.0, total_weight)
    cumulative = 0.0
    for s, w in zip(candidates, weights):
        cumulative += w
        if target <= cumulative:
            return s
    return candidates[-1]


def convert_image_to_png(raw_bytes: bytes) -> bytes:
    """Validate downloaded avatar bytes and re-encode as PNG."""
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def convert_banner_to_png(raw_bytes: bytes, target_size: tuple[int, int] = BANNER_SIZE) -> bytes:
    """Center-crop background image to 2.5:1 ratio, resize to 600x240, and encode as PNG."""
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    w, h = img.size
    target_ratio = target_size[0] / target_size[1]
    if w / h > target_ratio:
        new_w = max(1, int(round(h * target_ratio)))
        left = (w - new_w) // 2
        img = img.crop((left, 0, left + new_w, h))
    else:
        new_h = max(1, int(round(w / target_ratio)))
        top = (h - new_h) // 2
        img = img.crop((0, top, w, top + new_h))

    img = img.resize(target_size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class AvatarStateStore:
    """Persistent state for current avatar/banner student and recent draw history."""

    def __init__(self, base_dir: Optional[str] = None):
        default_data_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
        )
        self.base_dir = base_dir or default_data_dir
        self.state_path = os.path.join(self.base_dir, "avatar_state.json")
        self.temp_dir = os.path.join(self.base_dir, "temp_avatar")
        self.data = self._load()

    def _load(self) -> dict:
        if not os.path.exists(self.state_path):
            return {}
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                return loaded
        except Exception as e:
            print(f"[DailyAvatar] Failed to load avatar_state.json: {e}", flush=True)
        return {}

    def save(self) -> None:
        """Atomically persist avatar rotation state to disk."""
        os.makedirs(self.base_dir, exist_ok=True)
        tmp_path = f"{self.state_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.state_path)

    def get_image_path(self, filename: Optional[str] = None) -> Optional[str]:
        fname = filename or self.data.get("image_file")
        if not fname:
            return None
        return os.path.join(self.temp_dir, fname)

    def cleanup_old_temp_files(self, keep_filenames: Iterable[str]) -> None:
        """Remove cached avatar/banner files no longer referenced by current state."""
        if not os.path.isdir(self.temp_dir):
            return
        keep_set = set(keep_filenames)
        for entry in os.listdir(self.temp_dir):
            if entry not in keep_set:
                target = os.path.join(self.temp_dir, entry)
                if os.path.isfile(target):
                    try:
                        os.remove(target)
                    except OSError as e:
                        print(f"[DailyAvatar] Failed removing old temp file {target}: {e}", flush=True)


class DailyAvatarCog(commands.Cog):
    """Automatically rotates the bot's avatar, banner & custom status daily at 00:00 KST."""

    def __init__(self, bot: commands.Bot, store: Optional[AvatarStateStore] = None):
        self.bot = bot
        self.store = store or AvatarStateStore()
        self._lock = asyncio.Lock()
        self._last_manual_ts = 0.0
        self._manual_in_progress = False
        self._ready_initialized = False

    def cog_unload(self) -> None:
        if self.daily_rotation.is_running():
            self.daily_rotation.cancel()

    async def fetch_students(self, session: aiohttp.ClientSession) -> list[dict]:
        """Fetch student metadata list from SchaleDB."""
        async with session.get(STUDENTS_JSON_URL, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"학생 목록 조회 실패 (HTTP {resp.status})")
            raw = await resp.json(content_type=None)
        if isinstance(raw, dict):
            return list(raw.values())
        if isinstance(raw, list):
            return raw
        raise RuntimeError("예상치 못한 학생 데이터 형식입니다.")

    async def rotate_avatar(self, source: str = "schedule") -> dict:
        """Pick a weighted student, update Discord avatar/banner/presence, and persist state."""
        async with self._lock:
            recent_history = [int(x) for x in (self.store.data.get("recent_history") or [])]
            if not recent_history and self.store.data.get("student_id") is not None:
                recent_history = [int(self.store.data["student_id"])]

            prev_avatar_file = self.store.data.get("image_file")
            prev_banner_file = self.store.data.get("banner_file")

            chosen: Optional[dict] = None
            avatar_png: Optional[bytes] = None
            banner_png: Optional[bytes] = None
            ssr_text = ""

            headers = {"User-Agent": "Mozilla/5.0"}
            async with aiohttp.ClientSession(headers=headers) as session:
                students = await self.fetch_students(session)
                tried_ids: set[int] = set()
                last_err: Optional[Exception] = None

                for _ in range(MAX_FETCH_RETRIES):
                    candidate = select_weighted_student(
                        students,
                        recent_history=recent_history,
                        exclude_ids=tried_ids,
                    )
                    sid = int(candidate["Id"])
                    tried_ids.add(sid)
                    icon_url = ICON_URL_TEMPLATE.format(student_id=sid)

                    try:
                        async with session.get(icon_url, timeout=aiohttp.ClientTimeout(total=15)) as ir:
                            if ir.status != 200:
                                raise RuntimeError(f"아이콘 다운로드 실패 (HTTP {ir.status})")
                            raw_img = await ir.read()
                        avatar_png = convert_image_to_png(raw_img)
                        chosen = candidate
                        ssr_text = clean_status_text(candidate.get("CharacterSSRNew", ""))
                        break
                    except Exception as e:
                        last_err = e
                        continue

                if chosen is None or avatar_png is None:
                    raise RuntimeError(f"캐릭터 이미지 가져오기 실패: {last_err}")

                bg_name = chosen.get("CollectionBG")
                if bg_name:
                    banner_url = BANNER_URL_TEMPLATE.format(bg_name=bg_name)
                    try:
                        async with session.get(banner_url, timeout=aiohttp.ClientTimeout(total=15)) as br:
                            if br.status == 200:
                                raw_bg = await br.read()
                                banner_png = convert_banner_to_png(raw_bg)
                            else:
                                print(f"[DailyAvatar] Banner HTTP {br.status} for {bg_name}", flush=True)
                    except Exception as e:
                        print(f"[DailyAvatar] Banner fetch failed ({bg_name}): {e}", flush=True)

            sid = int(chosen["Id"])
            student_name = str(chosen.get("Name", f"Student-{sid}"))
            new_avatar_file = f"current_avatar_{sid}.png"
            new_avatar_path = os.path.join(self.store.temp_dir, new_avatar_file)
            new_banner_file = f"current_banner_{sid}.png" if banner_png is not None else None
            new_banner_path = (
                os.path.join(self.store.temp_dir, new_banner_file) if new_banner_file else None
            )

            os.makedirs(self.store.temp_dir, exist_ok=True)
            with open(new_avatar_path, "wb") as f:
                f.write(avatar_png)
            if new_banner_path and banner_png is not None:
                with open(new_banner_path, "wb") as f:
                    f.write(banner_png)

            try:
                if banner_png is not None:
                    await self.bot.user.edit(avatar=avatar_png, banner=banner_png)
                else:
                    await self.bot.user.edit(avatar=avatar_png)
                await self.bot.change_presence(activity=discord.CustomActivity(name=ssr_text))
            except Exception:
                # Roll back newly written temp files if Discord API update fails
                if new_avatar_file != prev_avatar_file and os.path.exists(new_avatar_path):
                    try:
                        os.remove(new_avatar_path)
                    except OSError:
                        pass
                if new_banner_file and new_banner_file != prev_banner_file and new_banner_path and os.path.exists(new_banner_path):
                    try:
                        os.remove(new_banner_path)
                    except OSError:
                        pass
                raise

            keep_files = [new_avatar_file]
            if new_banner_file:
                keep_files.append(new_banner_file)
            self.store.cleanup_old_temp_files(keep_files)

            recent_history.append(sid)
            recent_history = recent_history[-HISTORY_WINDOW:]

            now_kst = datetime.datetime.now(KST)
            self.store.data["student_id"] = sid
            self.store.data["student_name"] = student_name
            self.store.data["character_ssr_new"] = ssr_text
            self.store.data["collection_bg"] = bg_name
            self.store.data["image_file"] = new_avatar_file
            self.store.data["banner_file"] = new_banner_file
            self.store.data["recent_history"] = recent_history
            self.store.data["updated_at"] = now_kst.isoformat(timespec="seconds")
            if source == "schedule":
                self.store.data["last_scheduled_date"] = now_kst.strftime("%Y-%m-%d")
            self.store.save()

            print(
                f"[DailyAvatar] Rotated ({source}) -> {student_name} ({sid}) | bg={bg_name} | {ssr_text}",
                flush=True,
            )
            return dict(self.store.data)

    @tasks.loop(time=datetime.time(hour=0, minute=0, tzinfo=KST))
    async def daily_rotation(self) -> None:
        """Run automatic rotation once per day at 00:00 KST."""
        today_kst = datetime.datetime.now(KST).strftime("%Y-%m-%d")
        # Guard against duplicate rotation on same-day bot restarts
        if self.store.data.get("last_scheduled_date") == today_kst:
            return
        try:
            await self.rotate_avatar(source="schedule")
        except Exception as e:
            print(f"[DailyAvatar] Scheduled rotation failed: {e}", flush=True)

    @daily_rotation.before_loop
    async def before_daily_rotation(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Restore saved custom status and start the daily KST scheduler once."""
        if self._ready_initialized:
            return
        self._ready_initialized = True

        saved_ssr = clean_status_text(self.store.data.get("character_ssr_new", ""))
        if saved_ssr:
            try:
                await self.bot.change_presence(activity=discord.CustomActivity(name=saved_ssr))
            except Exception as e:
                print(f"[DailyAvatar] Failed restoring presence: {e}", flush=True)

        if not self.daily_rotation.is_running():
            self.daily_rotation.start()

    def _build_avatar_embed(self, state: dict, title: str) -> tuple[discord.Embed, list[discord.File]]:
        """Build an embed with attached local avatar/banner thumbnails."""
        name = state.get("student_name", "알 수 없음")
        ssr = state.get("character_ssr_new", "-")
        updated_at = state.get("updated_at", "-")

        embed = discord.Embed(title=title, color=discord.Color.from_rgb(59, 130, 246))
        embed.add_field(name="학생", value=name, inline=True)
        embed.add_field(name="상태 메시지", value=ssr, inline=False)
        embed.set_footer(text=f"변경 시각 (KST): {updated_at}")

        files: list[discord.File] = []
        avatar_path = self.store.get_image_path(state.get("image_file"))
        if avatar_path and os.path.exists(avatar_path):
            files.append(discord.File(avatar_path, filename="avatar.png"))
            embed.set_thumbnail(url="attachment://avatar.png")

        banner_path = self.store.get_image_path(state.get("banner_file"))
        if banner_path and os.path.exists(banner_path):
            files.append(discord.File(banner_path, filename="banner.png"))
            embed.set_image(url="attachment://banner.png")

        return embed, files

    @app_commands.command(name="오늘프사", description="현재 적용된 봇 프로필 캐릭터와 상태 메시지를 확인합니다.")
    @app_commands.guild_only()
    async def cmd_today_avatar(self, interaction: discord.Interaction):
        state = self.store.data
        if not state.get("student_id"):
            await interaction.response.send_message(
                "아직 설정된 오늘의 캐릭터가 없습니다. `/프사변경`으로 바로 뽑거나 밤 12시(KST) 자동 변경을 기다려 주세요.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        embed, files = self._build_avatar_embed(state, "📸 오늘의 봇 프로필")
        if files:
            await interaction.followup.send(embed=embed, files=files, ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="프사변경", description="봇 프로필 사진·배너와 상태 메시지를 랜덤 블루아카이브 학생으로 즉시 변경합니다.")
    @app_commands.guild_only()
    async def cmd_change_avatar(self, interaction: discord.Interaction):
        if self._manual_in_progress:
            await interaction.response.send_message(
                "⏱️ 이미 프로필 변경이 진행 중입니다. 잠시 후 다시 시도해 주세요.",
                ephemeral=True,
            )
            return

        now = time.monotonic()
        elapsed = now - self._last_manual_ts
        if self._last_manual_ts > 0 and elapsed < MANUAL_CHANGE_COOLDOWN_SEC:
            remain = int(MANUAL_CHANGE_COOLDOWN_SEC - elapsed)
            mins, secs = divmod(remain, 60)
            await interaction.response.send_message(
                f"⏱️ 디스코드 프로필 변경 제한 보호를 위해 **{mins}분 {secs}초** 후에 다시 시도해 주세요.",
                ephemeral=True,
            )
            return

        self._manual_in_progress = True
        try:
            await interaction.response.defer(ephemeral=True)
            state = await self.rotate_avatar(source="manual")
            self._last_manual_ts = time.monotonic()
            embed, files = self._build_avatar_embed(state, "✨ 봇 프로필 변경 완료")
            if files:
                await interaction.followup.send(embed=embed, files=files, ephemeral=True)
            else:
                await interaction.followup.send(embed=embed, ephemeral=True)
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"❌ 디스코드 API 제한으로 프로필 변경에 실패했습니다: `{e}`",
                ephemeral=True,
            )
        except Exception as e:
            await interaction.followup.send(
                f"❌ 프로필 변경 중 오류가 발생했습니다: `{e}`",
                ephemeral=True,
            )
        finally:
            self._manual_in_progress = False
