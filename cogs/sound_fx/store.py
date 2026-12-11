"""Thread-safe per-guild JSON storage for SoundFX settings, custom sounds, and triggers."""

import asyncio
import hashlib
import json
import os
import shutil
import threading
from typing import Optional
import uuid

from .utils import (
    DEFAULT_AUTO_JOIN_MIN_USERS,
    DEFAULT_COOLDOWN_SEC,
    DEFAULT_GLOBAL_VOLUME,
    DEFAULT_LEAVE_DELAY_SEC,
    MAX_SOUND_NAME_LEN,
    MAX_SOUNDS_PER_GUILD,
)

SETTINGS_FIELDS = (
    "guild_name",
    "auto_join",
    "min_users",
    "leave_delay_sec",
    "cooldown_sec",
    "global_volume",
    "allowed_channel_ids",
)


def _atomic_write_json(path: str, payload: dict) -> None:
    """Write JSON via a temp file and os.replace to prevent partial writes."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _read_json_dict(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            return loaded
    except Exception as e:
        print(f"[SoundFX] Failed to load {path}: {e}", flush=True)
    return {}


class SoundConfigStore:
    """Per-guild split JSON store (settings.json, sounds.json, triggers.json) with auto-migration."""

    def __init__(self, base_dir: Optional[str] = None):
        default_data_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "data",
        )
        self.base_dir = base_dir or default_data_dir
        self.guilds_dir = os.path.join(self.base_dir, "guilds")
        self.legacy_config_path = os.path.join(self.base_dir, "sound_config.json")
        self.legacy_sounds_dir = os.path.join(self.base_dir, "sounds")

        self._guild_locks: dict[str, threading.Lock] = {}
        self._meta_lock = threading.Lock()
        self._cache: dict[str, dict] = {}

        self._migrate_legacy_if_needed()
        self._load_all_guilds()

    def _get_lock(self, guild_key: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._guild_locks.get(guild_key)
            if lock is None:
                lock = threading.Lock()
                self._guild_locks[guild_key] = lock
            return lock

    def guild_dir(self, guild_id: int | str) -> str:
        return os.path.join(self.guilds_dir, str(guild_id))

    def guild_sounds_dir(self, guild_id: int | str) -> str:
        return os.path.join(self.guild_dir(guild_id), "sounds")

    @staticmethod
    def sound_relpath(sound_id: str) -> str:
        return os.path.join("sounds", f"{sound_id}.pcm")

    def resolve_sound_path(self, guild_id: int | str, rel_path: str) -> str:
        """Resolve a stored relative PCM path against the guild directory (with legacy fallback)."""
        if os.path.isabs(rel_path):
            return rel_path
        guild_candidate = os.path.join(self.guild_dir(guild_id), rel_path)
        if os.path.exists(guild_candidate):
            return guild_candidate
        # Fallback for legacy relative paths like "sounds/<gid>/<id>.pcm"
        base_candidate = os.path.join(self.base_dir, rel_path)
        if os.path.exists(base_candidate):
            return base_candidate
        return guild_candidate

    @staticmethod
    def _default_settings(raw: Optional[dict] = None) -> dict:
        src = raw or {}
        return {
            "guild_name": src.get("guild_name", ""),
            "auto_join": bool(src.get("auto_join", True)),
            "min_users": int(src.get("min_users", DEFAULT_AUTO_JOIN_MIN_USERS)),
            "leave_delay_sec": int(src.get("leave_delay_sec", DEFAULT_LEAVE_DELAY_SEC)),
            "cooldown_sec": float(src.get("cooldown_sec", DEFAULT_COOLDOWN_SEC)),
            "global_volume": float(src.get("global_volume", DEFAULT_GLOBAL_VOLUME)),
            "allowed_channel_ids": list(src.get("allowed_channel_ids", [])),
        }

    def _migrate_legacy_if_needed(self) -> None:
        """One-time migration from legacy monolithic sound_config.json to per-guild files."""
        if not os.path.exists(self.legacy_config_path):
            return

        legacy_data = _read_json_dict(self.legacy_config_path)
        legacy_guilds = legacy_data.get("guilds")
        if not isinstance(legacy_guilds, dict):
            return

        bak_path = f"{self.legacy_config_path}.migrated.bak"
        if not os.path.exists(bak_path):
            shutil.copy2(self.legacy_config_path, bak_path)

        migrated_guilds = 0
        moved_files = 0
        for gid_str, raw_cfg in legacy_guilds.items():
            if not isinstance(raw_cfg, dict):
                continue
            gdir = self.guild_dir(gid_str)
            s_path = os.path.join(gdir, "settings.json")
            so_path = os.path.join(gdir, "sounds.json")
            t_path = os.path.join(gdir, "triggers.json")

            # Do not overwrite if this guild was already split
            if os.path.exists(s_path) and os.path.exists(so_path) and os.path.exists(t_path):
                continue

            settings = self._default_settings(raw_cfg)
            raw_sounds = raw_cfg.get("custom_sounds", {})
            if not isinstance(raw_sounds, dict):
                raw_sounds = {}
            new_sounds: dict[str, dict] = {}

            dst_sounds_dir = self.guild_sounds_dir(gid_str)
            os.makedirs(dst_sounds_dir, exist_ok=True)

            for sid, meta in raw_sounds.items():
                if not isinstance(meta, dict):
                    continue
                new_meta = dict(meta)
                old_rel = str(meta.get("file", ""))
                new_rel = self.sound_relpath(sid)
                dst_abs = os.path.join(gdir, new_rel)

                if not os.path.exists(dst_abs) and old_rel:
                    old_abs = old_rel if os.path.isabs(old_rel) else os.path.join(self.base_dir, old_rel)
                    if os.path.exists(old_abs):
                        shutil.move(old_abs, dst_abs)
                        moved_files += 1

                new_meta["file"] = new_rel
                new_sounds[sid] = new_meta

            raw_triggers = raw_cfg.get("triggers", {})
            if not isinstance(raw_triggers, dict):
                raw_triggers = {}

            _atomic_write_json(s_path, settings)
            _atomic_write_json(so_path, new_sounds)
            _atomic_write_json(t_path, raw_triggers)
            migrated_guilds += 1

        # Remove original legacy file now that .migrated.bak and split files are safely written
        try:
            os.remove(self.legacy_config_path)
        except OSError as e:
            print(f"[SoundFX] Could not remove migrated legacy config: {e}", flush=True)

        # Clean up empty legacy sounds directories
        if os.path.isdir(self.legacy_sounds_dir):
            for entry in os.listdir(self.legacy_sounds_dir):
                sub = os.path.join(self.legacy_sounds_dir, entry)
                if os.path.isdir(sub) and not os.listdir(sub):
                    try:
                        os.rmdir(sub)
                    except OSError:
                        pass
            if not os.listdir(self.legacy_sounds_dir):
                try:
                    os.rmdir(self.legacy_sounds_dir)
                except OSError:
                    pass

        print(
            f"[SoundFX] Migrated legacy sound_config.json -> guilds/ ({migrated_guilds} guilds, {moved_files} PCM files moved; backup: {os.path.basename(bak_path)})",
            flush=True,
        )

    def _load_guild_from_disk(self, guild_key: str) -> dict:
        """Load guild JSON files and prune orphan custom triggers."""
        gdir = self.guild_dir(guild_key)
        settings = self._default_settings(_read_json_dict(os.path.join(gdir, "settings.json")))
        sounds = _read_json_dict(os.path.join(gdir, "sounds.json"))
        triggers = _read_json_dict(os.path.join(gdir, "triggers.json"))

        # Prune orphan custom triggers referencing missing sound_ids
        orphans = [
            tkey
            for tkey, entry in list(triggers.items())
            if isinstance(entry, dict)
            and entry.get("sound_type") == "custom"
            and str(entry.get("sound_id", "")) not in sounds
        ]
        if orphans:
            for tkey in orphans:
                triggers.pop(tkey, None)
            print(
                f"[SoundFX] Pruned {len(orphans)} orphan custom trigger(s) in guild {guild_key}",
                flush=True,
            )
            _atomic_write_json(os.path.join(gdir, "triggers.json"), triggers)

        return {
            **settings,
            "custom_sounds": sounds,
            "triggers": triggers,
        }

    def _load_all_guilds(self) -> None:
        if not os.path.isdir(self.guilds_dir):
            return
        for entry in sorted(os.listdir(self.guilds_dir)):
            full = os.path.join(self.guilds_dir, entry)
            if os.path.isdir(full) and entry.isdigit():
                self._cache[entry] = self._load_guild_from_disk(entry)

    def get_guild(self, guild_id: int) -> dict:
        """Return cached guild config, loading from disk or initializing defaults on demand."""
        key = str(guild_id)
        cfg = self._cache.get(key)
        if cfg is None:
            if os.path.isdir(self.guild_dir(key)):
                cfg = self._load_guild_from_disk(key)
            else:
                cfg = {
                    **self._default_settings(),
                    "custom_sounds": {},
                    "triggers": {},
                }
            self._cache[key] = cfg
        return cfg

    def sync_guild_name(self, guild_id: int, guild_name: str) -> bool:
        """Update stored guild_name in settings.json when changed."""
        cfg = self.get_guild(guild_id)
        if guild_name and cfg.get("guild_name") != guild_name:
            cfg["guild_name"] = guild_name
            self.save_settings(guild_id)
            return True
        return False

    def save_settings(self, guild_id: int) -> None:
        key = str(guild_id)
        cfg = self.get_guild(guild_id)
        payload = {field: cfg[field] for field in SETTINGS_FIELDS if field in cfg}
        with self._get_lock(key):
            _atomic_write_json(os.path.join(self.guild_dir(key), "settings.json"), payload)

    def save_sounds(self, guild_id: int) -> None:
        key = str(guild_id)
        cfg = self.get_guild(guild_id)
        with self._get_lock(key):
            _atomic_write_json(os.path.join(self.guild_dir(key), "sounds.json"), cfg["custom_sounds"])

    def save_triggers(self, guild_id: int) -> None:
        key = str(guild_id)
        cfg = self.get_guild(guild_id)
        with self._get_lock(key):
            _atomic_write_json(os.path.join(self.guild_dir(key), "triggers.json"), cfg["triggers"])

    def save_guild(self, guild_id: int) -> None:
        self.save_settings(guild_id)
        self.save_sounds(guild_id)
        self.save_triggers(guild_id)

    async def async_save_settings(self, guild_id: int) -> None:
        await asyncio.to_thread(self.save_settings, guild_id)

    async def async_save_sounds(self, guild_id: int) -> None:
        await asyncio.to_thread(self.save_sounds, guild_id)

    async def async_save_triggers(self, guild_id: int) -> None:
        await asyncio.to_thread(self.save_triggers, guild_id)

    async def async_sync_guild_name(self, guild_id: int, guild_name: str) -> bool:
        return await asyncio.to_thread(self.sync_guild_name, guild_id, guild_name)

    def copy_custom_sound(
        self,
        src_guild_id: int,
        src_sound_id: str,
        dst_guild_id: int,
        uploader_id: int,
        new_name: Optional[str] = None,
    ) -> tuple[str, str]:
        """Import a single custom sound into dst_guild using a hardlink (fallback to copy2)."""
        src_cfg = self.get_guild(src_guild_id)
        src_meta = src_cfg.get("custom_sounds", {}).get(src_sound_id)
        if not src_meta:
            raise ValueError("원본 서버에서 해당 커스텀 사운드를 찾을 수 없습니다.")

        src_pcm_path = self.resolve_sound_path(src_guild_id, src_meta["file"])
        if not os.path.exists(src_pcm_path):
            raise ValueError("원본 서버의 사운드 파일이 디스크에 존재하지 않습니다.")

        with open(src_pcm_path, "rb") as f:
            src_hash = hashlib.sha256(f.read()).hexdigest()

        dst_cfg = self.get_guild(dst_guild_id)
        dst_sounds = dst_cfg["custom_sounds"]

        if new_name is not None:
            clean_name = new_name.strip()
            if not clean_name or len(clean_name) > MAX_SOUND_NAME_LEN:
                raise ValueError(f"사운드 이름은 공백 제외 1~{MAX_SOUND_NAME_LEN}자 사이여야 합니다.")
            if any(m["name"].lower() == clean_name.lower() for m in dst_sounds.values()):
                raise ValueError(f"현재 서버에 이미 같은 이름의 사운드(`{clean_name}`)가 있습니다.")
            target_name = clean_name
        else:
            base_name = src_meta["name"]
            existing_by_lower = {m["name"].lower(): (sid, m) for sid, m in dst_sounds.items()}
            if base_name.lower() in existing_by_lower:
                ex_sid, ex_meta = existing_by_lower[base_name.lower()]
                ex_path = self.resolve_sound_path(dst_guild_id, ex_meta["file"])
                # Reuse existing sound entry when name and SHA-256 audio bytes match
                if os.path.exists(ex_path):
                    with open(ex_path, "rb") as ef:
                        if hashlib.sha256(ef.read()).hexdigest() == src_hash:
                            return ex_sid, ex_meta["name"]

                # Disambiguate colliding sound names with _2, _3, ... within MAX_SOUND_NAME_LEN
                idx = 2
                while True:
                    suffix = f"_{idx}"
                    candidate_name = base_name[: MAX_SOUND_NAME_LEN - len(suffix)] + suffix
                    if candidate_name.lower() not in existing_by_lower:
                        target_name = candidate_name
                        break
                    idx += 1
            else:
                target_name = base_name

        if len(dst_sounds) >= MAX_SOUNDS_PER_GUILD:
            raise ValueError(f"현재 서버 커스텀 사운드 한도({MAX_SOUNDS_PER_GUILD}개)를 초과했습니다.")

        dst_sound_id = uuid.uuid4().hex[:12]
        rel_path = self.sound_relpath(dst_sound_id)
        dst_pcm_path = self.resolve_sound_path(dst_guild_id, rel_path)
        os.makedirs(os.path.dirname(dst_pcm_path), exist_ok=True)

        # Prefer hardlink to avoid duplicating PCM data; fall back to copy across filesystems
        try:
            os.link(src_pcm_path, dst_pcm_path)
        except OSError:
            shutil.copy2(src_pcm_path, dst_pcm_path)

        dst_sounds[dst_sound_id] = {
            "name": target_name,
            "file": rel_path,
            "duration_sec": src_meta["duration_sec"],
            "volume": src_meta.get("volume"),
            "uploaded_by": uploader_id,
        }
        return dst_sound_id, target_name
