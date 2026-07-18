import os
import aiohttp
import tempfile
import asyncio
import re
import zipfile
import contextlib
import hashlib
import shutil
import time
import json
import uuid
from astrbot.api.event import filter, AstrMessageEvent, MessageEventResult
from astrbot.api.star import Context, Star, register
from astrbot.api import logger, AstrBotConfig
from astrbot.api.message_components import File, Reply, Video

@register("astrbot_plugin_osu_preview", "ZHAO20060708", "osu! Headless Previewer", "1.7.0")
class OsuPreviewPlugin(Star):
    HELP_ALIASES = {"help", "-h", "--help", "帮助", "幫助", "?", "？"}
    VIDEO_RETENTION_SECONDS = 30 * 60
    STALE_VIDEO_SECONDS = 24 * 60 * 60

    RULESET_IDS = {
        "osu": "0",
        "standard": "0",
        "std": "0",
        "taiko": "1",
        "catch": "2",
        "ctb": "2",
        "mania": "3",
    }
    ALLOWED_MODS = {"EZ", "HR", "HD", "FL", "DT", "HT"}
    ALLOWED_RESOLUTIONS = {"720p", "1080p"}
    ALLOWED_FPS = {30, 60}

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.preview_api_url = os.getenv(
            "OSU_PREVIEW_API_URL",
            "http://osu-previewer:3000/api/record_sync",
        )
        self.preview_status_url = os.getenv(
            "OSU_PREVIEW_STATUS_URL",
            "http://osu-previewer:3000/api/status",
        )
        engine_base_url = self.preview_status_url.rsplit("/", 1)[0]
        self.preview_inspect_url = f"{engine_base_url}/inspect"
        self.preview_cancel_url = f"{engine_base_url}/cancel"
        # AstrBot and NapCat are separate containers. Both mount /AstrBot/data,
        # while their /tmp directories are private. Keep outgoing videos in the
        # shared data mount until NapCat has had enough time to upload them.
        astrbot_data_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..")
        )
        plugin_data_dir = os.path.join(
            astrbot_data_dir,
            "plugin_data",
            "astrbot_plugin_osu_preview",
        )
        # The renderer is a separate image in the public distribution. Compose
        # mounts this directory at /root/.local/share/osu/Downloads inside the
        # renderer, so no lazer source tree or runtime database lives in the
        # AstrBot plugin repository.
        self.downloads_dir = os.path.join(plugin_data_dir, "beatmaps")
        os.makedirs(self.downloads_dir, exist_ok=True)
        self.video_output_dir = os.path.join(
            plugin_data_dir,
            "videos",
        )
        os.makedirs(self.video_output_dir, exist_ok=True)
        self._cleanup_stale_videos()
        self.render_cache_dir = os.path.join(
            plugin_data_dir,
            "render_cache",
        )
        os.makedirs(self.render_cache_dir, exist_ok=True)
        self.inspection_cache_dir = os.path.join(
            plugin_data_dir,
            "difficulty_cache",
        )
        os.makedirs(self.inspection_cache_dir, exist_ok=True)

        self.default_difficulty = str(config.get("default_difficulty", "")).strip()
        self.default_scroll_speed = str(config.get("default_scroll_speed", 28)).strip()
        self.default_ruleset = str(config.get("default_ruleset", "mania")).strip()
        self.default_mods = str(config.get("default_mods", "")).strip()
        self.default_skin = str(config.get("default_skin", "")).strip()
        self.default_resolution = self.normalize_resolution(
            config.get("default_resolution", "720p")
        )
        self.default_fps = self.normalize_fps(config.get("default_fps", 60))
        self.max_download_bytes = max(1, int(config.get("max_download_mb", 100))) * 1024 * 1024
        self.render_timeout = max(60, int(config.get("render_timeout_seconds", 600)))
        self.strip_video = bool(config.get("download_without_video", True))
        self.strip_storyboard = bool(config.get("download_without_storyboard", True))
        self.strip_background = bool(config.get("download_without_background", False))
        self.cache_retention_days = max(1, int(config.get("cache_retention_days", 7)))
        self.cache_max_bytes = max(1, int(config.get("cache_max_gb", 5))) * 1024 ** 3
        self._cleanup_render_cache()

        self._render_queue: list[dict] = []
        self._queue_guard = asyncio.Lock()
        self._active_ticket: dict | None = None

        self.is_ready = False

        self.mirrors = [
            "https://api.nerinyan.moe/d/{}",
            "https://catboy.best/d/{}",
            "https://osu.direct/api/d/{}",
        ]

        # 渲染引擎由顶层 Compose 独立管理；插件只等待服务就绪。
        asyncio.create_task(self.start_engine())

    def _cleanup_render_cache(self):
        cutoff = time.time() - self.cache_retention_days * 86400
        files = []
        with contextlib.suppress(OSError):
            for name in os.listdir(self.render_cache_dir):
                path = os.path.join(self.render_cache_dir, name)
                if not name.endswith(".mp4") or not os.path.isfile(path):
                    continue
                stat = os.stat(path)
                if stat.st_mtime < cutoff:
                    os.remove(path)
                else:
                    files.append((stat.st_mtime, stat.st_size, path))

        total = sum(size for _, size, _ in files)
        for _, size, path in sorted(files):
            if total <= self.cache_max_bytes:
                break
            with contextlib.suppress(OSError):
                os.remove(path)
                total -= size

    async def _enqueue_render(self, owner: str, label: str) -> tuple[dict, int]:
        ticket = {
            "id": uuid.uuid4().hex[:8],
            "owner": owner,
            "label": label,
            "ready": asyncio.Event(),
            "cancelled": False,
        }
        async with self._queue_guard:
            self._render_queue.append(ticket)
            position = len(self._render_queue)
            if position == 1:
                ticket["ready"].set()
        return ticket, position

    async def _release_render(self, ticket: dict):
        async with self._queue_guard:
            if ticket in self._render_queue:
                self._render_queue.remove(ticket)
            if self._active_ticket is ticket:
                self._active_ticket = None
            if self._render_queue:
                self._render_queue[0]["ready"].set()

    async def _activate_render(self, ticket: dict) -> bool:
        await ticket["ready"].wait()
        async with self._queue_guard:
            if ticket["cancelled"] or ticket not in self._render_queue:
                return False
            self._active_ticket = ticket
            return True

    @staticmethod
    def _sha256_file(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    async def _render_cache_path(self, payload: dict, source_path: str | None) -> str:
        identity = payload["beatmap"]
        if source_path and os.path.isfile(source_path):
            identity = await asyncio.to_thread(self._sha256_file, source_path)
        cache_input = {
            "renderer": "osu-preview-1.7.0",
            "source": identity,
            "options": payload,
        }
        encoded = json.dumps(
            cache_input,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return os.path.join(
            self.render_cache_dir,
            f"{hashlib.sha256(encoded).hexdigest()}.mp4",
        )

    async def _inspect_difficulties(self, beatmap_path: str) -> list[dict]:
        source_path = os.path.join(self.downloads_dir, os.path.basename(beatmap_path))
        identity: dict[str, object] = {"beatmap": beatmap_path, "inspector": 1}
        with contextlib.suppress(OSError):
            stat = os.stat(source_path)
            identity.update({"size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
        cache_name = hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode("utf-8")
        ).hexdigest() + ".json"
        cache_path = os.path.join(self.inspection_cache_dir, cache_name)
        try:
            with open(cache_path, "r", encoding="utf-8") as cached:
                difficulties = json.load(cached)
            if isinstance(difficulties, list) and difficulties:
                return difficulties
        except (OSError, ValueError, TypeError):
            pass

        timeout = aiohttp.ClientTimeout(total=180, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                self.preview_inspect_url,
                json={"beatmap": beatmap_path},
            ) as response:
                if response.status != 200:
                    raise ValueError(f"谱面检查失败：HTTP {response.status} - {await response.text()}")
                data = await response.json()
        difficulties = list(data.get("difficulties") or [])
        if difficulties:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                delete=False,
                suffix=".json.tmp",
                dir=self.inspection_cache_dir,
            ) as temporary:
                json.dump(difficulties, temporary, ensure_ascii=False)
                temporary_path = temporary.name
            os.replace(temporary_path, cache_path)
        return difficulties

    @staticmethod
    def _format_duration(seconds: float) -> str:
        seconds = max(0, int(round(seconds)))
        return f"{seconds // 60:02d}:{seconds % 60:02d}"

    @classmethod
    def _format_difficulty_list(cls, difficulties: list[dict]) -> str:
        mode_names = {0: "osu", 1: "taiko", 2: "catch", 3: "mania"}
        lines = ["难度列表（按 Nomod 星级从低到高）："]
        for index, item in enumerate(difficulties, 1):
            ruleset = int(item.get("Ruleset", 0))
            keys = int(item.get("Keys", 0))
            mode = f"{keys}K" if ruleset == 3 and keys else mode_names.get(ruleset, str(ruleset))
            lines.append(
                f"{index}. {float(item.get('Stars', 0)):.2f}★ "
                f"{item.get('Name', '?')} | {mode} | "
                f"{cls._format_duration(float(item.get('LengthSeconds', 0)))} | "
                f"BPM {float(item.get('BPM', 0)):.0f}"
            )
        return "\n".join(lines)

    @staticmethod
    def _sender_id(event: AstrMessageEvent) -> str:
        with contextlib.suppress(Exception):
            return str(event.get_sender_id())
        return "unknown"

    def _cleanup_stale_videos(self):
        cutoff = time.time() - self.STALE_VIDEO_SECONDS
        with contextlib.suppress(OSError):
            for filename in os.listdir(self.video_output_dir):
                if not filename.startswith("preview_") or not filename.endswith(".mp4"):
                    continue
                path = os.path.join(self.video_output_dir, filename)
                with contextlib.suppress(OSError):
                    if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                        os.remove(path)

    @staticmethod
    def _iter_message_components(event: AstrMessageEvent):
        """Yield quoted components first, followed by the command message."""
        components = list(getattr(event.message_obj, "message", []) or [])
        quoted = []
        for component in components:
            if isinstance(component, Reply) and component.chain:
                quoted.extend(component.chain)
        return quoted + components

    @classmethod
    def _find_attached_osz(cls, event: AstrMessageEvent) -> File | None:
        for component in cls._iter_message_components(event):
            if not isinstance(component, File):
                continue
            name = os.path.basename(str(component.name or "").replace("\\", "/"))
            if name.casefold().endswith(".osz"):
                return component
        return None

    @staticmethod
    def _looks_like_explicit_beatmap(value: str) -> bool:
        value = str(value or "").strip()
        return bool(
            value.isdigit()
            or re.search(r"/(?:beatmapsets|beatmaps)/\d+", value, re.IGNORECASE)
            or value.casefold().endswith(".osz")
        )

    def _inspect_attached_osz(self, path: str) -> dict[str, object]:
        """Validate a user-provided archive and read enough metadata to reselect it."""
        try:
            with zipfile.ZipFile(path, "r") as archive:
                entries = archive.infolist()
                osu_entries = [
                    entry for entry in entries if entry.filename.casefold().endswith(".osu")
                ]
                if not osu_entries:
                    raise ValueError("引用的文件不是有效的 .osz：里面没有 .osu 谱面。")

                total_size = 0
                for entry in entries:
                    normalised = entry.filename.replace("\\", "/")
                    parts = [part for part in normalised.split("/") if part]
                    if normalised.startswith("/") or ".." in parts:
                        raise ValueError("引用的 .osz 包含不安全的文件路径，已拒绝处理。")
                    total_size += entry.file_size

                if total_size > self.max_download_bytes * 10:
                    raise ValueError("引用的 .osz 解压后体积过大，已拒绝处理。")
                if archive.testzip() is not None:
                    raise ValueError("引用的 .osz 已损坏，压缩包校验失败。")

                first_metadata: dict[str, object] = {
                    "set_id": None,
                    "difficulty": "",
                    "title": "",
                    "artist": "",
                    "difficulties": [],
                }
                difficulties: list[str] = []
                for entry in osu_entries:
                    if entry.file_size > 16 * 1024 * 1024:
                        raise ValueError("引用的 .osz 含有异常大的 .osu 文件，已拒绝处理。")
                    text = archive.read(entry).decode("utf-8-sig", errors="ignore")

                    def field(name: str) -> str:
                        match = re.search(
                            rf"(?m)^{re.escape(name)}\s*:\s*(.*?)\s*$", text
                        )
                        return match.group(1).strip() if match else ""

                    set_id_text = field("BeatmapSetID")
                    set_id = int(set_id_text) if set_id_text.lstrip("-").isdigit() else None
                    metadata = {
                        "set_id": set_id if set_id and set_id > 0 else None,
                        "difficulty": field("Version"),
                        "title": field("Title"),
                        "artist": field("Artist"),
                    }
                    if not first_metadata["difficulty"]:
                        first_metadata = metadata
                    if metadata["set_id"]:
                        first_metadata["set_id"] = metadata["set_id"]

                    difficulty_name = str(metadata["difficulty"] or "")
                    if difficulty_name and difficulty_name not in difficulties:
                        difficulties.append(difficulty_name)

                first_metadata["difficulties"] = difficulties
                return first_metadata
        except zipfile.BadZipFile as exc:
            raise ValueError("引用的文件不是有效的 .osz 压缩包。") from exc
        except RuntimeError as exc:
            raise ValueError("引用的 .osz 无法读取，可能使用了不支持的加密。") from exc

    async def _cache_attached_osz(self, component: File) -> tuple[str, str, dict[str, object]]:
        display_name = os.path.basename(
            str(component.name or "quoted.osz").replace("\\", "/")
        ) or "quoted.osz"
        if not display_name.casefold().endswith(".osz"):
            raise ValueError("请引用一个 .osz 谱面包。")

        source = await component.get_file(allow_return_url=True)
        if not source:
            raise ValueError("无法取得引用文件，可能是 QQ 文件链接已失效。")

        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".osz.download",
            prefix="quoted_",
            dir=self.downloads_dir,
        ) as temporary:
            raw_path = temporary.name

        try:
            if source.startswith(("http://", "https://")):
                timeout = aiohttp.ClientTimeout(total=180, connect=30)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(source, allow_redirects=True) as response:
                        if response.status != 200:
                            raise ValueError(f"引用文件下载失败：HTTP {response.status}。")
                        content_length = int(response.headers.get("Content-Length", 0) or 0)
                        if content_length > self.max_download_bytes:
                            raise ValueError("引用的 .osz 超过插件配置的下载大小上限。")

                        downloaded = 0
                        with open(raw_path, "wb") as output:
                            async for chunk in response.content.iter_chunked(256 * 1024):
                                downloaded += len(chunk)
                                if downloaded > self.max_download_bytes:
                                    raise ValueError("引用的 .osz 超过插件配置的下载大小上限。")
                                output.write(chunk)
            else:
                source_path = os.path.abspath(source)
                if not os.path.isfile(source_path):
                    raise ValueError("QQ 返回的引用文件路径不存在。")
                if os.path.getsize(source_path) > self.max_download_bytes:
                    raise ValueError("引用的 .osz 超过插件配置的下载大小上限。")
                await asyncio.to_thread(shutil.copyfile, source_path, raw_path)

            metadata = await asyncio.to_thread(self._inspect_attached_osz, raw_path)

            def sha256_file() -> str:
                digest = hashlib.sha256()
                with open(raw_path, "rb") as source_file:
                    for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                        digest.update(chunk)
                return digest.hexdigest()

            digest = await asyncio.to_thread(sha256_file)
            prefix = str(metadata.get("set_id") or "quoted")
            cached_path = os.path.join(
                self.downloads_dir,
                f"{prefix}.qq-{digest[:16]}.osz",
            )
            if os.path.exists(cached_path):
                os.remove(raw_path)
            else:
                os.replace(raw_path, cached_path)
            os.chmod(cached_path, 0o644)
            return cached_path, display_name, metadata
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(raw_path)
            raise

    async def _delete_video_later(self, path: str):
        await asyncio.sleep(self.VIDEO_RETENTION_SECONDS)
        with contextlib.suppress(OSError):
            os.remove(path)

    def normalize_ruleset(self, ruleset: str) -> str:
        """Convert user-friendly mode names to the numeric IDs expected by osu!."""
        value = str(ruleset or self.default_ruleset).strip().lower()
        if value in {"0", "1", "2", "3"}:
            return value
        return self.RULESET_IDS.get(value, "3")

    @classmethod
    def normalize_resolution(cls, value: str) -> str:
        resolution = str(value or "720p").strip().lower()
        if resolution in {"720", "1080"}:
            resolution += "p"
        if resolution not in cls.ALLOWED_RESOLUTIONS:
            raise ValueError("分辨率只支持 720p 或 1080p。")
        return resolution

    @classmethod
    def normalize_fps(cls, value: str) -> int:
        fps_text = str(value or "60").strip().lower()
        if fps_text.endswith("fps"):
            fps_text = fps_text[:-3].strip()
        try:
            fps = int(fps_text)
        except ValueError as exc:
            raise ValueError("帧率只支持 30fps 或 60fps，最高 60fps。") from exc
        if fps not in cls.ALLOWED_FPS:
            raise ValueError("帧率只支持 30fps 或 60fps，最高 60fps。")
        return fps

    @classmethod
    def normalize_mods(cls, value: str) -> str:
        """Validate the supported mod subset and normalise custom DT/HT rates."""
        if not str(value or "").strip():
            return ""

        ordered: list[str] = []
        normalised: dict[str, str] = {}

        for chunk in re.split(r"[,+;\s]+", str(value).strip().upper()):
            if not chunk:
                continue

            custom_rate = re.fullmatch(r"(DT|HT)[:=](\d+(?:\.\d+)?)", chunk)
            if custom_rate:
                acronym = custom_rate.group(1)
                rate = float(custom_rate.group(2))
                if acronym == "DT" and not 1.01 <= rate <= 2.00:
                    raise ValueError("DT 倍率必须在 1.01x 到 2.00x 之间。")
                if acronym == "HT" and not 0.50 <= rate <= 0.99:
                    raise ValueError("HT 倍率必须在 0.50x 到 0.99x 之间。")
                specs = [(acronym, f"{acronym}={rate:g}")]
            else:
                if ":" in chunk or "=" in chunk or len(chunk) % 2:
                    raise ValueError(
                        f"MOD 格式错误：{chunk}。可用 EZ HR HD FL DT HT，"
                        "自定义倍率写 DT=1.25 或 HT=0.65。"
                    )
                specs = [(chunk[i : i + 2], chunk[i : i + 2]) for i in range(0, len(chunk), 2)]

            for acronym, spec in specs:
                if acronym not in cls.ALLOWED_MODS:
                    raise ValueError(
                        f"不支持 MOD：{acronym}。只允许 EZ HR HD FL DT HT。"
                    )
                if acronym not in ordered:
                    ordered.append(acronym)
                normalised[acronym] = spec

        selected = set(ordered)
        if {"DT", "HT"} <= selected:
            raise ValueError("DT 和 HT 互斥，不能一起使用。")
        if {"EZ", "HR"} <= selected:
            raise ValueError("EZ 和 HR 互斥，不能一起使用。")

        return ",".join(normalised[acronym] for acronym in ordered)

    @classmethod
    def parse_time_value(cls, value: str, label: str) -> float:
        text = str(value or "").strip()
        try:
            if ":" in text:
                minutes, seconds = text.split(":", 1)
                result = int(minutes) * 60 + float(seconds)
            else:
                result = float(text)
        except ValueError as exc:
            raise ValueError(f"{label}格式错误，请写秒数或 mm:ss。") from exc
        if result < 0 or result > 7200:
            raise ValueError(f"{label}必须在 0 到 7200 秒之间。")
        return result

    @classmethod
    def parse_preview_options(
        cls,
        difficulty: str,
        speed: str,
        ruleset: str,
        mods: str,
        resolution: str,
        fps: str,
        clip: str = "",
        start: str = "",
        duration: str = "",
    ) -> tuple[str, str, str, str, str, int | None, float | None, float, float, bool]:
        """Parse optional arguments while accepting named options in any position."""
        parsed_difficulty = ""
        parsed_speed = ""
        parsed_ruleset = ""
        parsed_mods: list[str] = []
        parsed_resolution = ""
        parsed_fps: int | None = None
        target_star: float | None = None
        clip_start = 0.0
        clip_duration = 0.0
        chorus = False

        values = (difficulty, speed, ruleset, mods, resolution, fps, clip, start, duration)
        for index, raw_value in enumerate(values):
            value = str(raw_value or "").strip()
            if not value:
                continue

            star_match = re.fullmatch(r"(?:sr|star|星级)\s*[:=]\s*(\d+(?:\.\d+)?)", value, re.IGNORECASE)
            if star_match:
                target_star = float(star_match.group(1))
                if not 0 <= target_star <= 20:
                    raise ValueError("目标星级必须在 0★ 到 20★ 之间。")
                continue

            if value.casefold() in {"chorus", "高潮", "高密度"}:
                chorus = True
                clip_duration = clip_duration or 30
                continue

            clip_match = re.fullmatch(r"clip\s*[:=]\s*(.+)", value, re.IGNORECASE)
            if clip_match:
                clip_duration = cls.parse_time_value(clip_match.group(1), "片段时长")
                continue

            start_match = re.fullmatch(r"(?:start|起点)\s*[:=]\s*(.+)", value, re.IGNORECASE)
            if start_match:
                clip_start = cls.parse_time_value(start_match.group(1), "片段起点")
                continue

            duration_match = re.fullmatch(r"(?:duration|时长)\s*[:=]\s*(.+)", value, re.IGNORECASE)
            if duration_match:
                clip_duration = cls.parse_time_value(duration_match.group(1), "片段时长")
                continue

            resolution_match = re.fullmatch(
                r"(?:(?:resolution|res|分辨率)\s*[:=]\s*)?(720|1080)p?",
                value,
                re.IGNORECASE,
            )
            if resolution_match and (
                value.lower().endswith("p")
                or re.match(r"^(?:resolution|res|分辨率)\s*[:=]", value, re.IGNORECASE)
            ):
                parsed_resolution = f"{resolution_match.group(1)}p"
                continue

            if re.match(r"^(?:resolution|res|分辨率)\s*[:=]", value, re.IGNORECASE):
                raise ValueError("分辨率格式错误，请写成 720p、1080p 或 resolution=1080p。")

            fps_match = re.fullmatch(
                r"(?:(?:fps|帧率)\s*[:=]\s*)?(30|60)\s*fps|"
                r"(?:fps|帧率)\s*[:=]\s*(30|60)",
                value,
                re.IGNORECASE,
            )
            if fps_match:
                parsed_fps = int(fps_match.group(1) or fps_match.group(2))
                continue

            if re.fullmatch(r"\d+\s*fps", value, re.IGNORECASE) or re.match(
                r"^(?:fps|帧率)\s*[:=]", value, re.IGNORECASE
            ):
                raise ValueError("帧率格式错误，只支持 30fps 或 60fps，最高 60fps。")

            speed_match = re.fullmatch(
                r"(?:speed|流速)\s*[:=]\s*(\d+(?:\.\d+)?)",
                value,
                re.IGNORECASE,
            )
            if speed_match:
                parsed_speed = speed_match.group(1)
                continue

            if re.match(r"^(?:speed|流速)\s*[:=]", value, re.IGNORECASE):
                raise ValueError("流速格式错误，请写成 speed=28 或 流速=28。")

            lowered = value.casefold()
            if lowered in cls.RULESET_IDS or lowered in {"0", "1", "2", "3"}:
                parsed_ruleset = value
                continue

            if not parsed_speed and re.fullmatch(r"\d+(?:\.\d+)?", value):
                parsed_speed = value
                continue

            try:
                mod_candidate = cls.normalize_mods(value)
            except ValueError:
                mod_candidate = ""

            if mod_candidate:
                parsed_mods.append(mod_candidate)
                continue

            if index == 3:
                parsed_mods.append(value)
                continue

            if not parsed_difficulty:
                parsed_difficulty = value
            else:
                parsed_mods.append(value)

        if parsed_speed:
            scroll_speed = float(parsed_speed)
            if not 1 <= scroll_speed <= 40:
                raise ValueError("Mania 流速必须在 1 到 40 之间。")
            parsed_speed = f"{scroll_speed:g}"

        return (
            parsed_difficulty,
            parsed_speed,
            parsed_ruleset,
            cls.normalize_mods(",".join(parsed_mods)),
            parsed_resolution,
            parsed_fps,
            target_star,
            clip_start,
            clip_duration,
            chorus,
        )

    @staticmethod
    def get_help_text() -> str:
        return (
            "=== osu! 谱面无头渲染预览器 ===\n"
            "提供 osu! 谱面渲染、分段预览、队列和缓存。\n\n"
            "🎮 可用指令：\n"
            "/preview <谱面ID/链接> [难度] [模式] [speed=流速] [MOD] [画质] [片段]\n"
            "引用 .osz 后：/preview [难度序号/参数]，或 /preview list\n"
            "/preview status - 查看队列；/preview cancel - 取消自己的任务\n"
            "/preview help 或 /preview_help - 显示此帮助\n\n"
            "📋 参数详解：\n"
            "- 谱面：支持 Beatmap ID、BeatmapSet ID、osu! 官网链接或本地谱面名称。\n"
            "- 引用文件：回复含 .osz 的 QQ 消息后直接发送 /preview；多难度包按 lazer 实际星级从低到高排列，/preview 2 选择第二低星。引用模式下流速请写 speed=28，裸数字固定代表难度序号。\n"
            "- 难度 (可选)：支持部分名称匹配，例如 \"Insane\"。\n"
            "- Mania流速 (可选)：写成 speed=28 或 流速=28，范围 1-40；可放在任意可选参数位置。\n"
            "- 模式 (可选)：osu, mania, taiko, catch。\n"
            "- MOD (可选)：只允许 EZ HR HD FL DT HT；支持 HDHR、HD,HR 等写法。\n"
            "- DT/HT倍率：DT=1.25（1.01-2.00），HT=0.65（0.50-0.99）；DT 与 HT 互斥。\n"
            "- 星级选难：sr=4.5 会选 Nomod 星级最接近 4.5★ 的难度。\n"
            "- 片段：clip=30 录开头 30 秒；start=60 duration=30 从 60 秒录 30 秒；chorus 自动选高密度 30 秒。\n"
            "- 分辨率 (可选)：720p 或 1080p；默认 720p。\n"
            "- 帧率 (可选)：30fps 或 60fps；默认 60fps，最高 60fps。Android 7+ 可优先使用 720p60。\n"
            "- 省略的参数使用 AstrBot 插件配置里的默认值。\n\n"
            "💡 示例：\n"
            "  /preview 123456\n"
            "  /preview 123456 mania speed=30\n"
            "  /preview 123456 \"Extra\" mania speed=28 HD,DT=1.25\n"
            "  /preview 123456 mania 1080p 60fps\n"
            "  /preview 123456 mania 720p 30fps\n"
            "  /preview 123456 sr=4.5 mania HD clip=30\n"
            "  /preview 123456 mania start=01:00 duration=30\n"
            "  /preview 123456 mania chorus\n"
            "  （引用 .osz）/preview list\n"
            "  （引用 .osz）/preview 2 mania speed=30 HD 720p 60fps\n"
            "  /preview 123456 \"Extra\" 28 mania HDHR  （兼容旧写法）"
        )

    async def start_engine(self):
        logger.info(f"正在等待 osu! 预览引擎: {self.preview_status_url}")
        timeout = aiohttp.ClientTimeout(total=5)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(1, 61):
                try:
                    async with session.get(self.preview_status_url) as resp:
                        if resp.status == 200:
                            self.is_ready = True
                            logger.info("osu! 预览引擎已就绪。")
                            return
                        error = f"HTTP {resp.status}"
                except Exception as e:
                    error = str(e)

                if attempt == 1 or attempt % 12 == 0:
                    logger.info(
                        f"osu! 预览引擎尚未就绪（{error}），继续等待..."
                    )
                await asyncio.sleep(5)

        logger.error("等待 osu! 预览引擎超时，请检查 osu-previewer 容器日志。")

    async def download_osz(self, set_id: int) -> str:
        """从镜像站下载谱面，返回绝对路径，若失败返回 None"""
        cache_tag = (
            f"nv{int(self.strip_video)}-"
            f"sb{int(self.strip_storyboard)}-"
            f"bg{int(self.strip_background)}"
        )
        local_path = os.path.join(self.downloads_dir, f"{set_id}.{cache_tag}.osz")

        # 如果已经存在，直接返回
        if os.path.exists(local_path):
            return local_path

        timeout = aiohttp.ClientTimeout(total=120, connect=30)
        mirror_params = {
            "novideo": str(self.strip_video).lower(),
            "nostoryboard": str(self.strip_storyboard).lower(),
            "nobg": str(self.strip_background).lower(),
        }

        async with aiohttp.ClientSession() as session:
            for url_template in self.mirrors:
                download_url = url_template.format(set_id)
                for attempt in range(2):
                    raw_path = f"{local_path}.download"
                    try:
                        async with session.get(
                            download_url,
                            params=mirror_params,
                            timeout=timeout,
                            allow_redirects=True,
                        ) as resp:
                            if resp.status != 200:
                                continue

                            content_type = resp.headers.get('Content-Type', '')
                            if 'text/html' in content_type:
                                break # 谱面不存在

                            content_length = int(resp.headers.get("Content-Length", 0) or 0)
                            if content_length > self.max_download_bytes:
                                logger.warning(
                                    f"谱面 {set_id} 超过下载上限 "
                                    f"({content_length / 1024 / 1024:.1f} MB)"
                                )
                                break

                            with open(raw_path, 'wb') as f:
                                downloaded = 0
                                while True:
                                    chunk = await resp.content.read(8192)
                                    if not chunk:
                                        break
                                    downloaded += len(chunk)
                                    if downloaded > self.max_download_bytes:
                                        raise ValueError("谱面文件超过下载上限")
                                    f.write(chunk)

                            if os.path.getsize(raw_path) <= 1024:
                                os.remove(raw_path)
                                continue

                            # Keep the mirror's archive byte-for-byte. We only verify
                            # that the requested media filtering was honoured; the
                            # plugin no longer rewrites .osu files or removes assets.
                            await asyncio.to_thread(self._validate_mirror_osz, raw_path)
                            os.replace(raw_path, local_path)
                            return local_path
                    except Exception as e:
                        with contextlib.suppress(OSError):
                            os.remove(raw_path)
                        with contextlib.suppress(OSError):
                            os.remove(local_path)
                        logger.warning(f"下载 {download_url} 异常: {e}")
        return None

    def _validate_mirror_osz(self, path: str) -> None:
        """Validate a mirror-filtered archive without modifying any of its bytes."""
        video_extensions = {
            ".avi", ".flv", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".webm", ".wmv",
        }

        with zipfile.ZipFile(path, "r") as archive:
            entries = archive.infolist()
            if not any(info.filename.casefold().endswith(".osu") for info in entries):
                raise ValueError("下载结果不是有效的 .osz 谱面包")
            if archive.testzip() is not None:
                raise ValueError("镜像返回的 .osz 校验失败")

            names = [info.filename.replace("\\", "/").casefold() for info in entries]
            if self.strip_video and any(os.path.splitext(name)[1] in video_extensions for name in names):
                raise ValueError("镜像返回的谱面包仍包含视频")
            if self.strip_storyboard and any(
                name.endswith(".osb") or name.startswith(("sb/", "storyboard/"))
                for name in names
            ):
                raise ValueError("镜像返回的谱面包仍包含 Storyboard")

    async def resolve_beatmap_id(self, beatmap_id: int) -> int | None:
        """Resolve an individual Beatmap ID to its containing BeatmapSet ID."""
        lookup_url = f"https://osu.ppy.sh/beatmaps/{beatmap_id}"
        timeout = aiohttp.ClientTimeout(total=30, connect=10)

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    lookup_url,
                    allow_redirects=True,
                    headers={"User-Agent": "AstrBot-osu-preview/1.2"},
                ) as resp:
                    if resp.status != 200:
                        return None

                    match = re.search(r"/beatmapsets/(\d+)", str(resp.url))
                    if match:
                        return int(match.group(1))
        except Exception as e:
            logger.warning(f"解析 Beatmap ID {beatmap_id} 异常: {e}")

        return None

    @staticmethod
    def find_difficulty_name(osz_path: str, beatmap_id: int) -> str:
        """Read the requested difficulty name directly from the downloaded osz."""
        try:
            with zipfile.ZipFile(osz_path) as archive:
                for entry in archive.infolist():
                    if not entry.filename.lower().endswith(".osu"):
                        continue

                    text = archive.read(entry).decode("utf-8-sig", errors="ignore")
                    id_match = re.search(r"(?m)^BeatmapID\s*:\s*(\d+)\s*$", text)
                    if not id_match or int(id_match.group(1)) != beatmap_id:
                        continue

                    version_match = re.search(r"(?m)^Version\s*:\s*(.+?)\s*$", text)
                    return version_match.group(1).strip() if version_match else ""
        except (OSError, zipfile.BadZipFile) as e:
            logger.warning(f"读取谱面包难度信息失败: {e}")

        return ""

    @filter.command("preview")
    async def preview(
        self,
        event: AstrMessageEvent,
        beatmap: str = "",
        difficulty: str = "",
        speed: str = "",
        ruleset: str = "",
        mods: str = "",
        resolution: str = "",
        fps: str = "",
        clip: str = "",
        start: str = "",
        duration: str = "",
    ):
        '''
        预览 osu! 谱面
        用法: /preview <谱面ID/链接/名称> [难度] [模式] [speed=流速] [MOD] [分辨率] [帧率]
        或引用含 .osz 的 QQ 消息后发送 /preview [难度/模式/MOD/画质参数]
        示例: /preview 123456 "Insane" mania speed=28 HD,HR 1080p 60fps
        '''
        beatmap_value = str(beatmap or "").strip()
        action = beatmap_value.casefold()

        if action in {"status", "状态", "queue", "队列"}:
            async with self._queue_guard:
                active = self._active_ticket
                waiting = max(0, len(self._render_queue) - (1 if active else 0))
                if active:
                    text = f"正在渲染：{active['label']}\n等待队列：{waiting} 个任务"
                else:
                    text = f"当前没有渲染任务。\n等待队列：{waiting} 个任务"
            yield event.plain_result(text)
            return

        if action in {"cancel", "取消", "stop", "停止"}:
            owner = self._sender_id(event)
            active_to_cancel = None
            cancelled_queued = False
            async with self._queue_guard:
                if self._active_ticket and self._active_ticket["owner"] == owner:
                    self._active_ticket["cancelled"] = True
                    active_to_cancel = self._active_ticket
                else:
                    for ticket in list(self._render_queue):
                        if ticket["owner"] == owner and ticket is not self._active_ticket:
                            ticket["cancelled"] = True
                            self._render_queue.remove(ticket)
                            ticket["ready"].set()
                            if self._render_queue:
                                self._render_queue[0]["ready"].set()
                            cancelled_queued = True
                            break
            if active_to_cancel:
                with contextlib.suppress(Exception):
                    async with aiohttp.ClientSession() as session:
                        await session.post(self.preview_cancel_url, timeout=10)
                yield event.plain_result("已取消你当前的渲染任务。")
            elif cancelled_queued:
                yield event.plain_result("已从等待队列移除你的任务。")
            else:
                yield event.plain_result("你当前没有可取消的渲染任务。")
            return

        if beatmap_value.casefold() in self.HELP_ALIASES:
            yield event.plain_result(self.get_help_text())
            return

        attached_osz = self._find_attached_osz(event)
        list_aliases = {"list", "列表", "难度", "diffs"}
        list_requested = (
            attached_osz is not None and action in list_aliases
        ) or str(difficulty or "").strip().casefold() in list_aliases
        if str(difficulty or "").strip().casefold() in list_aliases:
            difficulty = ""
        # For a quoted archive, a bare number is an intuitive difficulty index
        # (/preview 2 = the second difficulty), not a BeatmapSet ID.
        attachment_mode = attached_osz is not None and not (
            beatmap_value.casefold().endswith(".osz")
            or re.search(r"/(?:beatmapsets|beatmaps)/\d+", beatmap_value, re.IGNORECASE)
        )
        quoted_difficulty_index: int | None = None

        if attachment_mode:
            if list_requested:
                beatmap_value = ""
            elif str(duration or "").strip():
                yield event.plain_result("引用 .osz 时参数过多，请检查命令格式。")
                return
            # With no beatmap argument, AstrBot binds the first optional token to
            # `beatmap`. Shift all tokens left so quoted-file commands retain the
            # exact same option parser and ordering flexibility as ID commands.
            if not list_requested:
                difficulty, speed, ruleset, mods, resolution, fps, clip, start, duration = (
                    beatmap_value,
                    difficulty,
                    speed,
                    ruleset,
                    mods,
                    resolution,
                    fps,
                    clip,
                    start,
                )
                beatmap_value = ""
                if re.fullmatch(r"[1-9]\d*", difficulty.strip()):
                    quoted_difficulty_index = int(difficulty)
                    difficulty = ""
        elif not beatmap_value:
            yield event.plain_result(
                "请填写谱面 ID/链接，或引用一条包含 .osz 文件的 QQ 消息后发送 /preview。"
            )
            return

        if not self.is_ready:
            yield event.plain_result("后台渲染引擎还在初始化或启动失败，请稍后重试。")
            return

        try:
            difficulty, speed, ruleset, mods, resolution, fps, target_star, clip_start, clip_duration, chorus = self.parse_preview_options(
                difficulty,
                speed,
                ruleset,
                mods,
                resolution,
                fps,
                clip,
                start,
                duration,
            )
        except ValueError as e:
            yield event.plain_result(str(e))
            return

        set_id = None
        requested_beatmap_id = None
        local_osz_path: str | None = None
        numeric_id = int(beatmap_value) if beatmap_value.isdigit() else None

        set_match = re.search(
            r"beatmapsets/(\d+)(?:#[^/\s]+/(\d+))?",
            beatmap_value,
            re.IGNORECASE,
        )
        beatmap_match = re.search(r"/beatmaps/(\d+)", beatmap_value, re.IGNORECASE)

        if set_match:
            set_id = int(set_match.group(1))
            if set_match.group(2):
                requested_beatmap_id = int(set_match.group(2))
        elif beatmap_match:
            requested_beatmap_id = int(beatmap_match.group(1))
            set_id = await self.resolve_beatmap_id(requested_beatmap_id)
            if set_id is None:
                yield event.plain_result(f"无法解析 Beatmap ID {requested_beatmap_id}。")
                return
        elif numeric_id is not None:
            # Preserve the old behaviour by trying the number as a set ID first.
            # If that archive does not exist, retry it as an individual Beatmap ID.
            set_id = numeric_id

        target_beatmap_arg = beatmap_value

        if attachment_mode and attached_osz is not None:
            yield event.plain_result("正在读取引用消息里的 .osz 谱面包...")
            try:
                local_osz_path, display_name, metadata = await self._cache_attached_osz(
                    attached_osz
                )
            except ValueError as e:
                yield event.plain_result(str(e))
                return
            except Exception as e:
                logger.exception("读取引用 .osz 失败")
                yield event.plain_result(f"读取引用 .osz 失败：{e}")
                return

            target_beatmap_arg = (
                "/root/.local/share/osu/Downloads/"
                + os.path.basename(local_osz_path)
            )
            difficulties = list(metadata.get("difficulties") or [])
            if quoted_difficulty_index is not None:
                if quoted_difficulty_index > len(difficulties):
                    yield event.plain_result(
                        f"这个 .osz 只有 {len(difficulties)} 个难度，"
                        f"不能选第 {quoted_difficulty_index} 个。"
                    )
                    return
            elif not difficulty.strip() and not self.default_difficulty:
                # The renderer owns the actual star calculation. Its index 1 is
                # the lowest-star difficulty, rather than archive entry order.
                quoted_difficulty_index = 1

            title = str(metadata.get("title") or "").strip()
            artist = str(metadata.get("artist") or "").strip()
            description = f"{artist} - {title}" if artist and title else display_name
            yield event.plain_result(f"已读取引用谱面：{description}，正在准备渲染...")
            if len(difficulties) > 1:
                selected = (
                    quoted_difficulty_index
                    if quoted_difficulty_index is not None
                    else 1
                )
                yield event.plain_result(
                    f"共 {len(difficulties)} 个难度，按实际星级从低到高选择；"
                    f"当前第 {selected} 个。"
                )

        elif set_id:
            yield event.plain_result(f"正在识别谱面编号 {beatmap_value} 并下载谱面包...")
            local_osz_path = await self.download_osz(set_id)

            if local_osz_path is None and numeric_id is not None:
                resolved_set_id = await self.resolve_beatmap_id(numeric_id)
                if resolved_set_id is not None and resolved_set_id != numeric_id:
                    requested_beatmap_id = numeric_id
                    set_id = resolved_set_id
                    yield event.plain_result(
                        f"识别为 Beatmap ID {numeric_id}，"
                        f"对应 BeatmapSet ID {set_id}。"
                    )
                    local_osz_path = await self.download_osz(set_id)

            if local_osz_path:
                # 映射到容器内的路径
                # Renderer 共享目录：/AstrBot/data/plugin_data/astrbot_plugin_osu_preview/beatmaps/<id>.osz
                # 容器内： /root/.local/share/osu/Downloads/<id>.osz
                target_beatmap_arg = (
                    "/root/.local/share/osu/Downloads/"
                    + os.path.basename(local_osz_path)
                )
                if requested_beatmap_id and not difficulty.strip():
                    detected_difficulty = self.find_difficulty_name(
                        local_osz_path,
                        requested_beatmap_id,
                    )
                    if detected_difficulty:
                        difficulty = detected_difficulty
                        yield event.plain_result(f"已定位难度：{detected_difficulty}。")

                yield event.plain_result("谱面下载完成，正在准备渲染...")
            else:
                yield event.plain_result(
                    f"找不到谱面编号 {beatmap_value}，已取消渲染。"
                )
                return
        else:
            yield event.plain_result(f"正在准备渲染谱面 {beatmap_value}，请稍候...")

        effective_difficulty = difficulty.strip() or self.default_difficulty
        effective_speed = speed.strip() or self.default_scroll_speed
        effective_ruleset = self.normalize_ruleset(ruleset)
        try:
            effective_resolution = self.normalize_resolution(
                resolution or self.default_resolution
            )
            effective_fps = self.normalize_fps(fps or self.default_fps)
        except ValueError as e:
            yield event.plain_result(str(e))
            return
        try:
            effective_mods = self.normalize_mods(mods.strip() or self.default_mods)
        except ValueError as e:
            yield event.plain_result(str(e))
            return

        payload = {
            "beatmap": target_beatmap_arg,
            "ruleset": effective_ruleset,
            "resolution": effective_resolution,
            "fps": effective_fps,
        }
        if effective_difficulty:
            payload["difficulty"] = effective_difficulty
        if quoted_difficulty_index is not None:
            payload["difficulty_index"] = quoted_difficulty_index
        if effective_speed and effective_ruleset == "3":
            try:
                scroll_speed = float(effective_speed)
            except ValueError:
                yield event.plain_result("默认 Mania 流速不是数字，请检查插件配置。")
                return
            if not 1 <= scroll_speed <= 40:
                yield event.plain_result("Mania 流速必须在 1 到 40 之间。")
                return
            effective_speed = f"{scroll_speed:g}"
            payload["speed"] = effective_speed
        if effective_mods:
            payload["mods"] = effective_mods
        if self.default_skin:
            payload["skin"] = self.default_skin

        owner = self._sender_id(event)
        label = os.path.basename(local_osz_path) if local_osz_path else target_beatmap_arg
        ticket, position = await self._enqueue_render(owner, label)
        if position > 1:
            yield event.plain_result(f"已进入渲染队列，前方还有 {position - 1} 个任务。")

        try:
            if not await self._activate_render(ticket):
                yield event.plain_result("这个渲染任务已取消。")
                return

            inspected: list[dict] = []
            if list_requested or target_star is not None or chorus:
                try:
                    inspected = await self._inspect_difficulties(target_beatmap_arg)
                except Exception as exc:
                    logger.exception("谱面难度检查失败")
                    yield event.plain_result(f"读取谱面难度失败：{exc}")
                    return
                if not inspected:
                    yield event.plain_result("这个谱面包里没有可用难度。")
                    return

            if list_requested:
                yield event.plain_result(self._format_difficulty_list(inspected))
                return

            if target_star is not None:
                selected_index, selected = min(
                    enumerate(inspected, 1),
                    key=lambda pair: abs(float(pair[1].get("Stars", 0)) - target_star),
                )
                payload.pop("difficulty", None)
                payload["difficulty_index"] = selected_index
                yield event.plain_result(
                    f"目标 {target_star:g}★，已选最接近的第 {selected_index} 个难度："
                    f"{float(selected.get('Stars', 0)):.2f}★ {selected.get('Name', '?')}"
                )

            selected_inspection: dict | None = None
            if inspected:
                selected_index = int(payload.get("difficulty_index", 0) or 0)
                if 1 <= selected_index <= len(inspected):
                    selected_inspection = inspected[selected_index - 1]
                elif payload.get("difficulty"):
                    wanted = str(payload["difficulty"]).casefold()
                    selected_inspection = next(
                        (
                            item for item in inspected
                            if wanted in str(item.get("Name", "")).casefold()
                        ),
                        None,
                    )
                selected_inspection = selected_inspection or inspected[0]

            if chorus and selected_inspection:
                clip_start = float(selected_inspection.get("ChorusStartSeconds", 0))
                clip_duration = clip_duration or 30
                yield event.plain_result(
                    f"已选取高密度片段：{self._format_duration(clip_start)} 起，"
                    f"时长 {clip_duration:g} 秒。"
                )
            elif clip_start > 0 and clip_duration <= 0:
                clip_duration = 30

            if clip_duration > 0:
                if selected_inspection:
                    map_length = float(selected_inspection.get("LengthSeconds", 0))
                    if map_length > 0 and clip_start >= map_length:
                        yield event.plain_result(
                            f"片段起点超出谱面长度 "
                            f"{self._format_duration(map_length)}。"
                        )
                        return
                    if map_length > 0:
                        clip_duration = min(clip_duration, max(0.1, map_length - clip_start))
                payload["clip_start"] = round(clip_start, 3)
                payload["clip_duration"] = round(clip_duration, 3)

            cache_path = await self._render_cache_path(payload, local_osz_path)
            if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0:
                with contextlib.suppress(OSError):
                    os.utime(cache_path, None)
                yield event.plain_result("命中已渲染缓存，直接发视频。")
                yield event.chain_result([Video.fromFileSystem(cache_path)])
                return

            if effective_ruleset == "3":
                yield event.plain_result(f"Mania 流速：{effective_speed}")
            quality_message = f"视频规格：{effective_resolution} {effective_fps}fps"
            if clip_duration > 0:
                quality_message += f"，片段 {clip_duration:g} 秒"
            yield event.plain_result(quality_message)

            try:
                timeout = aiohttp.ClientTimeout(total=self.render_timeout, connect=10)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(self.preview_api_url, json=payload) as resp:
                        if resp.status != 200:
                            error_info = await resp.text()
                            if ticket["cancelled"]:
                                yield event.plain_result("渲染任务已取消。")
                            else:
                                yield event.plain_result(
                                    f"渲染失败: HTTP {resp.status} - {error_info}"
                                )
                            return

                        video_data = await resp.read()
                if ticket["cancelled"]:
                    yield event.plain_result("渲染任务已取消。")
                    return
                with tempfile.NamedTemporaryFile(
                    delete=False,
                    suffix=".mp4.tmp",
                    prefix="render_",
                    dir=self.render_cache_dir,
                ) as tmp_file:
                    tmp_file.write(video_data)
                    temporary_cache_path = tmp_file.name
                os.chmod(temporary_cache_path, 0o644)
                os.replace(temporary_cache_path, cache_path)
                self._cleanup_render_cache()
                yield event.chain_result([Video.fromFileSystem(cache_path)])
            except Exception as exc:
                if ticket["cancelled"]:
                    yield event.plain_result("渲染任务已取消。")
                else:
                    logger.error(f"Error connecting to osu_preview_api: {exc}")
                    yield event.plain_result(
                        f"连接渲染服务器失败或发生内部错误: {exc}"
                    )
        finally:
            await self._release_render(ticket)

    @filter.command("preview_help")
    async def preview_help(self, event: AstrMessageEvent):
        '''
        获取 osu! 谱面预览器的帮助信息
        '''
        yield event.plain_result(self.get_help_text())
