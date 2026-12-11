"""Constants, emoji/sticker trigger parsers, and Discord message formatters for SoundFX."""

import io
import re
from typing import Optional, Sequence

from PIL import Image
import emoji

# --- Configurable Constants ---
DEFAULT_AUTO_JOIN_MIN_USERS = 2
DEFAULT_LEAVE_DELAY_SEC = 20
DEFAULT_COOLDOWN_SEC = 3.0
DEFAULT_GLOBAL_VOLUME = 1.0

MAX_SOUND_NAME_LEN = 30
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_SOUND_DURATION_SEC = 10
MAX_SOUNDS_PER_GUILD = 50
MAX_CONCURRENT_TRACKS = 5
MAX_PCM_CACHE_BYTES = 16 * 1024 * 1024
ALLOWED_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".webm"}
FRAME_BYTES = 3840  # 20ms of 48kHz, 16-bit signed LE stereo PCM
STICKER_WAIT_TIMEOUT_SEC = 60

CUSTOM_EMOJI_RE = re.compile(r"^<(a?):([A-Za-z0-9_]+):(\d+)>$")
EMOJI_NAME_RE = re.compile(r"^[A-Za-z0-9_]{2,32}$")
MAX_EMOJI_IMAGE_BYTES = 256 * 1024
LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


def _normalize_unicode_emoji(text: str) -> str:
    return text.replace("\ufe0f", "")


def parse_custom_emoji(text: str) -> Optional[tuple[int, str, bool]]:
    """Return (emoji_id, name, animated) if text is strictly a Discord custom emoji, else None."""
    s = (text or "").strip()
    if not s:
        return None
    m = CUSTOM_EMOJI_RE.fullmatch(s)
    if not m:
        return None
    return (int(m.group(3)), m.group(2), bool(m.group(1)))


def validate_emoji_name(raw_name: str) -> str:
    """Validate Discord custom emoji naming rules (2-32 ASCII alphanumeric/underscore chars)."""
    name = (raw_name or "").strip()
    if not EMOJI_NAME_RE.fullmatch(name):
        raise ValueError("이모지 이름은 영문·숫자·언더스코어(`_`)만 사용해 2~32자로 입력해 주세요.")
    return name


def sanitize_emoji_name(raw_name: str) -> str:
    """Normalize an arbitrary string into a valid Discord custom emoji name."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "", (raw_name or "").strip())[:32]
    if not cleaned:
        return "emoji"
    if len(cleaned) == 1:
        return f"{cleaned}_"
    return cleaned


def shrink_static_emoji_if_needed(
    image_bytes: bytes, max_bytes: int = MAX_EMOJI_IMAGE_BYTES
) -> bytes:
    """Resize a static PNG emoji if it exceeds Discord's 256KB upload limit."""
    if len(image_bytes) <= max_bytes:
        return image_bytes

    with Image.open(io.BytesIO(image_bytes)) as img:
        rgba = img.convert("RGBA")
        for dim in (128, 96, 64):
            resized = rgba.resize((dim, dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data

    raise ValueError("이미지 용량이 256KB를 초과하여 이모지로 등록할 수 없습니다.")


def parse_standalone_emoji(text: str) -> Optional[tuple[str, str]]:
    """Return (trigger_key, display) if text is strictly a single emoji, else None."""
    s = (text or "").strip()
    if not s:
        return None

    m = CUSTOM_EMOJI_RE.fullmatch(s)
    if m:
        return (f"custom_emoji:{m.group(3)}", s)

    matches = emoji.emoji_list(s)
    if len(matches) == 1 and matches[0]["match_start"] == 0 and matches[0]["match_end"] == len(s):
        norm = _normalize_unicode_emoji(s)
        return (f"unicode_emoji:{norm}", s)

    return None


def parse_message_trigger(
    content: str,
    stickers: Sequence,
    attachments: Sequence,
) -> Optional[tuple[str, str]]:
    """Return (trigger_key, display) if message is a standalone emoji or sticker."""
    if attachments:
        return None

    stripped = (content or "").strip()
    if stickers:
        if stripped == "" and len(stickers) == 1:
            st = stickers[0]
            return (f"sticker:{st.id}", f"스티커: {st.name}")
        return None

    return parse_standalone_emoji(stripped)


def _split_lines_for_messages(
    lines: list[str],
    first_limit: int,
    cont_limit: int,
) -> list[list[str]]:
    """Pack rendered lines into chunks without breaking any single line."""
    if not lines:
        return []

    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    limit = first_limit

    for line in lines:
        sep = 1 if current else 0
        if current and current_len + sep + len(line) > limit:
            chunks.append(current)
            current = [line]
            current_len = len(line)
            limit = cont_limit
        else:
            current.append(line)
            current_len += sep + len(line)

    if current:
        chunks.append(current)
    return chunks


def _wrap_tokens_as_lines(tokens: Sequence[str], max_line_len: int = 240, sep: str = ", ") -> list[str]:
    """Pack inline tokens into compact comma-separated lines."""
    lines: list[str] = []
    cur = ""
    for tok in tokens:
        if not cur:
            cur = tok
        elif len(cur) + len(sep) + len(tok) <= max_line_len:
            cur += sep + tok
        else:
            lines.append(cur)
            cur = tok
    if cur:
        lines.append(cur)
    return lines


def _format_sound_list_messages(
    custom_sounds: dict,
    global_volume: float,
    guild_sb_names: Sequence[str],
    default_sb_names: Sequence[str],
) -> list[str]:
    """Render full /사운드목록 output split cleanly across Discord 2000-char messages."""
    lines: list[str] = []

    if custom_sounds:
        global_pct = int(round(global_volume * 100))
        lines.append(f"**🎵 커스텀 사운드 ({len(custom_sounds)}/{MAX_SOUNDS_PER_GUILD})**")
        for m in custom_sounds.values():
            vol_str = (
                f"개별 {int(round(m['volume'] * 100))}%"
                if m.get("volume") is not None
                else f"글로벌 {global_pct}%"
            )
            lines.append(f"• `{m['name']}` ({m['duration_sec']}초, {vol_str})")
    else:
        lines.append("**🎵 커스텀 사운드 (0)**")
        lines.append("없음 (`/사운드업로드`로 추가 가능)")

    lines.append("")
    lines.append(f"**🔊 서버 사운드보드 ({len(guild_sb_names)})**")
    if guild_sb_names:
        lines.extend(_wrap_tokens_as_lines([f"`{name}`" for name in guild_sb_names]))
    else:
        lines.append("없음")

    if default_sb_names:
        lines.append("")
        lines.append(f"**✨ 기본 사운드보드 ({len(default_sb_names)})**")
        lines.extend(_wrap_tokens_as_lines([f"`{name}`" for name in default_sb_names]))

    raw_chunks = _split_lines_for_messages(lines, first_limit=1800, cont_limit=1800)

    # Move trailing bold section headers to the next chunk so they are not orphaned
    for idx in range(len(raw_chunks) - 1):
        while raw_chunks[idx] and raw_chunks[idx][-1] == "":
            raw_chunks[idx].pop()
        if raw_chunks[idx] and raw_chunks[idx][-1].startswith("**"):
            header_line = raw_chunks[idx].pop()
            raw_chunks[idx + 1].insert(0, header_line)
            while raw_chunks[idx] and raw_chunks[idx][-1] == "":
                raw_chunks[idx].pop()

    cleaned_chunks: list[list[str]] = []
    for chunk in raw_chunks:
        while chunk and chunk[0] == "":
            chunk.pop(0)
        while chunk and chunk[-1] == "":
            chunk.pop()
        if chunk:
            cleaned_chunks.append(chunk)

    total_parts = len(cleaned_chunks)
    if total_parts <= 1:
        return ["\n".join(cleaned_chunks[0])] if cleaned_chunks else ["등록된 사운드가 없습니다."]

    return [
        f"**📋 사운드 목록 ({idx}/{total_parts})**\n" + "\n".join(chunk)
        for idx, chunk in enumerate(cleaned_chunks, start=1)
    ]
