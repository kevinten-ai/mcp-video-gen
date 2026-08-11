from __future__ import annotations
import asyncio
import ipaddress
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mcp.server.models import InitializationOptions
import mcp.types as types
from mcp.server import NotificationOptions, Server
import mcp.server.stdio

from .io_limits import MAX_PATH_CHARS, save_new_bytes, stream_to_new_file
from .providers import (
    register_provider,
    get_provider,
    list_providers as get_all_providers,
)
from .providers.ark import ArkVideoProvider
from .providers.kling import KlingProvider
from .providers.minimax import MiniMaxProvider
from .providers.dashscope import DashScopeProvider
from .providers.siliconflow import SiliconFlowProvider
from .providers.vidu import ViduProvider

try:
    from .providers.veo import VeoProvider
except ImportError:
    VeoProvider = None  # google-auth not installed
from .audio import (
    register_tts,
    register_music,
    list_tts as get_all_tts,
    list_music as get_all_music,
)
from .audio.minimax_tts import MiniMaxTTSProvider
from .audio.minimax_music import MiniMaxMusicProvider

try:
    from .audio.google_lyria import GoogleLyriaProvider
    from .audio.google_tts import GoogleTTSProvider
    from .audio.google_stt import transcribe as google_transcribe
except ImportError:
    GoogleLyriaProvider = None
    GoogleTTSProvider = None
    google_transcribe = None

VIDEO_OUTPUT_DIR = os.getenv("VIDEO_OUTPUT_DIR", os.path.join(os.getcwd(), "output"))
MAX_REMOTE_MEDIA_BYTES = 512 * 1024 * 1024
MAX_AUDIO_OUTPUT_BYTES = 50 * 1024 * 1024
MAX_PROMPT_CHARS = 20_000
MAX_TASK_ID_CHARS = 2_048
MAX_PROVIDER_NAME_CHARS = 64
MAX_MODEL_CHARS = 256
MAX_ERROR_CHARS = 4_096
MAX_TEXT_CHARS = 20_000
MAX_MUSIC_PROMPT_CHARS = 300
MAX_LYRICS_CHARS = 600
MAX_VOICE_ID_CHARS = 256
MAX_LANGUAGE_CODE_CHARS = 32
ASPECT_RATIOS = ["16:9", "9:16", "1:1"]

server = Server("mcp-video-gen")


def _init_providers() -> None:
    """Register providers based on available environment variables."""
    ark_key = os.getenv("ARK_VIDEO_API_KEY", "") or os.getenv("ARK_API_KEY", "")
    if ark_key:
        register_provider(ArkVideoProvider(ark_key))

    kling_ak = os.getenv("KLING_ACCESS_KEY", "")
    kling_sk = os.getenv("KLING_SECRET_KEY", "")
    if kling_ak and kling_sk:
        register_provider(KlingProvider(kling_ak, kling_sk))

    minimax_key = os.getenv("MINIMAX_API_KEY", "")
    if minimax_key:
        minimax_host = os.getenv("MINIMAX_API_HOST", "https://api.minimax.chat")
        register_provider(MiniMaxProvider(minimax_key, minimax_host))

    dashscope_key = os.getenv("DASHSCOPE_API_KEY", "")
    if dashscope_key:
        register_provider(DashScopeProvider(dashscope_key))

    siliconflow_key = os.getenv("SILICONFLOW_API_KEY", "")
    if siliconflow_key:
        register_provider(SiliconFlowProvider(siliconflow_key))

    vidu_key = os.getenv("VIDU_API_KEY", "")
    if vidu_key:
        register_provider(ViduProvider(vidu_key))

    # Veo (Google Vertex AI) — API key or ADC auth
    gcp_project = os.getenv("GCP_PROJECT_ID", "")
    gcp_api_key = os.getenv("GEMINI_API_KEY", "") or os.getenv("GCP_API_KEY", "")
    if gcp_project and (gcp_api_key or VeoProvider is not None):
        gcp_region = os.getenv("GCP_REGION", "us-central1")
        # VeoProvider handles auth internally (API key preferred, ADC fallback)
        try:
            from .providers.veo import VeoProvider as _Veo

            register_provider(_Veo(gcp_project, gcp_region))
        except ImportError:
            pass  # google-auth not installed and no API key fallback possible

    # Audio providers (TTS + Music)
    if minimax_key:
        minimax_host = os.getenv("MINIMAX_API_HOST", "https://api.minimax.chat")
        register_tts(MiniMaxTTSProvider(minimax_key, minimax_host))
        register_music(MiniMaxMusicProvider(minimax_key, minimax_host))

    # Google Lyria (music) — works with Vertex AI API key
    if gcp_project and (gcp_api_key or GoogleLyriaProvider is not None):
        gcp_region = os.getenv("GCP_REGION", "us-central1")
        if GoogleLyriaProvider is not None:
            register_music(GoogleLyriaProvider(gcp_project, gcp_region))

    # Google TTS — requires ADC (OAuth2), does NOT work with API keys
    if GoogleTTSProvider is not None:
        try:
            import google.auth

            google.auth.default()
            register_tts(GoogleTTSProvider())
        except Exception:
            pass  # ADC not configured, skip Google TTS


_init_providers()


@server.list_resources()
async def handle_list_resources() -> list[types.Resource]:
    resources = []
    for name, provider in get_all_providers().items():
        if provider.models:
            resources.append(
                types.Resource(
                    uri=f"providers://models/{name}",
                    name=f"{name} Models",
                    description=f"Available models for {name}: {', '.join(provider.models.keys())}",
                    mimeType="text/markdown",
                )
            )
    if not resources:
        resources.append(
            types.Resource(
                uri="providers://models",
                name="Model Catalog",
                description="No providers configured. Set API keys to enable providers.",
                mimeType="text/markdown",
            )
        )
    return resources


@server.read_resource()
async def handle_read_resource(uri: types.AnyUrl) -> str:
    uri_str = str(uri)
    if uri_str == "providers://models":
        return "# Model Catalog\n\nNo providers configured. Set API keys to enable providers."
    # providers://models/<provider_name>
    if uri_str.startswith("providers://models/"):
        provider_name = uri_str.split("/")[-1]
        provider = get_provider(provider_name)
        if not provider:
            return f"Unknown provider: {provider_name}"
        models = provider.models
        if not models:
            return f"No model catalog for {provider_name}"
        lines = [f"# {provider_name.title()} Models\n"]
        lines.append(f"**Default**: `{provider.default_model}`\n")
        lines.append("| Model ID | Name | Resolution | Pricing |")
        lines.append("|---|---|---|---|")
        for mid, info in models.items():
            default_marker = " **(default)**" if mid == provider.default_model else ""
            lines.append(
                f"| `{mid}` | {info.get('name', mid)}{default_marker} | {info.get('resolution', '-')} | {info.get('pricing', '-')} |"
            )
        lines.append(
            "\nPass `model` parameter to `generate_video` to use a specific model."
        )
        return "\n".join(lines)
    raise ValueError(f"Unknown resource: {uri_str}")


def _default_provider_name() -> str | None:
    """Return the default provider name (prefer free providers)."""
    providers = get_all_providers()
    preferred = os.getenv("DEFAULT_VIDEO_PROVIDER", "")
    if preferred in providers:
        return preferred
    for name in ("ark", "dashscope", "kling", "siliconflow", "vidu", "minimax", "veo"):
        if name in providers:
            return name
    return None


async def _try_download(
    url: str, output_dir: str, prefix: str, ext: str = "mp4"
) -> str | None:
    """Try to download file to local disk. Returns filepath or None on failure."""
    if (
        not isinstance(output_dir, str)
        or not output_dir
        or len(output_dir) > MAX_PATH_CHARS
    ):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    hostname = parsed.hostname
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not hostname:
        return None
    normalized_host = hostname.rstrip(".").lower()
    if normalized_host == "localhost" or normalized_host.endswith(
        (".localhost", ".local")
    ):
        return None
    try:
        address = ipaddress.ip_address(normalized_host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        return None
    try:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        filepath = out / f"{_output_basename(prefix)}.{ext}"
        async with httpx.AsyncClient(follow_redirects=True) as client:
            async with client.stream("GET", url, timeout=120.0) as resp:
                if resp.status_code != 200:
                    return None
                await stream_to_new_file(
                    resp, filepath, max_bytes=MAX_REMOTE_MEDIA_BYTES
                )
                return str(filepath)
    except Exception:
        pass
    return None


def _output_basename(prefix: str) -> str:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return f"{prefix}_{timestamp}"


def _save_audio_bytes(
    data: bytes, output_dir: str, prefix: str, ext: str = "mp3"
) -> str:
    """Save raw audio bytes to disk."""
    if (
        not isinstance(output_dir, str)
        or not output_dir
        or len(output_dir) > MAX_PATH_CHARS
    ):
        raise ValueError("Invalid output directory")
    if ext not in {"mp3", "wav"}:
        raise ValueError("Unsupported audio extension")
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    filepath = out / f"{_output_basename(prefix)}.{ext}"
    save_new_bytes(filepath, data, max_bytes=MAX_AUDIO_OUTPUT_BYTES)
    return str(filepath)


@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    providers = get_all_providers()
    provider_names = list(providers.keys())
    default = _default_provider_name()

    tools = [
        types.Tool(
            name="generate_video",
            description=f"Generate a video from a text prompt (text-to-video) or from an image + prompt (image-to-video, ark/veo). Available providers: {', '.join(provider_names) or 'none configured'}. Default: {default or 'none'}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Text prompt describing the video to generate",
                        "minLength": 1,
                        "maxLength": MAX_PROMPT_CHARS,
                    },
                    "provider": {
                        "type": "string",
                        "description": f"Provider to use: {', '.join(provider_names)}. Default: {default}",
                        "enum": provider_names if provider_names else ["none"],
                        "minLength": 1,
                        "maxLength": MAX_PROVIDER_NAME_CHARS,
                    },
                    "image_url": {
                        "type": "string",
                        "description": "Reference image for image-to-video generation (ark/veo). Accepts: local file path, HTTP URL, or gs:// URI. Optional.",
                        "minLength": 1,
                        "maxLength": MAX_PATH_CHARS,
                    },
                    "duration": {
                        "type": "integer",
                        "description": "Video duration in seconds, 1-10; exact support is provider-dependent. Default: 5",
                        "default": 5,
                        "minimum": 1,
                        "maximum": 10,
                    },
                    "aspect_ratio": {
                        "type": "string",
                        "description": "Aspect ratio: 16:9, 9:16, or 1:1. Default: 16:9",
                        "enum": ASPECT_RATIOS,
                        "default": "16:9",
                    },
                    "model": {
                        "type": "string",
                        "description": "Model ID to use (optional, uses provider default if omitted). Check 'providers://models' resource for available models.",
                        "minLength": 1,
                        "maxLength": MAX_MODEL_CHARS,
                    },
                },
                "required": ["prompt"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="query_video_status",
            description="Query generation status and stream the result to a new local file, up to 512 MiB. Existing files are never overwritten.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "Task ID returned by generate_video",
                        "minLength": 1,
                        "maxLength": MAX_TASK_ID_CHARS,
                    },
                    "provider": {
                        "type": "string",
                        "description": f"Provider that was used: {', '.join(provider_names)}",
                        "enum": provider_names if provider_names else ["none"],
                        "minLength": 1,
                        "maxLength": MAX_PROVIDER_NAME_CHARS,
                    },
                    "output_directory": {
                        "type": "string",
                        "description": "Directory to save video. Optional.",
                        "minLength": 1,
                        "maxLength": MAX_PATH_CHARS,
                    },
                },
                "required": ["task_id", "provider"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="list_providers",
            description="List all available video, TTS, and music providers.",
            inputSchema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        ),
    ]

    # TTS tool
    tts_providers = get_all_tts()
    if tts_providers:
        tts_names = list(tts_providers.keys())
        default_tts = tts_names[0]
        tts_voice_desc = (
            "Voice ID. MiniMax: female-shaonv, male-qn-qingse, cute_boy, Charming_Lady. "
            "Google TTS: charon (male-en), achernar (female-en), charon-zh (male-zh), kore-zh (female-zh). Optional."
        )
        tools.append(
            types.Tool(
                name="generate_speech",
                description=f"Convert text to speech audio. Available TTS providers: {', '.join(tts_names)}. Default: {default_tts}.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "The text to convert to speech",
                            "minLength": 1,
                            "maxLength": MAX_TEXT_CHARS,
                        },
                        "provider": {
                            "type": "string",
                            "description": f"TTS provider: {', '.join(tts_names)}. Default: {default_tts}",
                            "enum": tts_names,
                            "minLength": 1,
                            "maxLength": MAX_PROVIDER_NAME_CHARS,
                        },
                        "voice_id": {
                            "type": "string",
                            "description": tts_voice_desc,
                            "minLength": 1,
                            "maxLength": MAX_VOICE_ID_CHARS,
                        },
                        "speed": {
                            "type": "number",
                            "description": "Speech speed (0.5-2.0). Default: 1.0",
                            "default": 1.0,
                            "minimum": 0.5,
                            "maximum": 2.0,
                        },
                        "output_directory": {
                            "type": "string",
                            "description": "Directory to save audio. Optional.",
                            "minLength": 1,
                            "maxLength": MAX_PATH_CHARS,
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            )
        )

    # Music tool
    music_providers = get_all_music()
    if music_providers:
        music_names = list(music_providers.keys())
        default_music = music_names[0]
        tools.append(
            types.Tool(
                name="generate_music",
                description=f"Generate music from a style prompt and optional lyrics. Available providers: {', '.join(music_names)}. Default: {default_music}. google-lyria: instrumental only, ~33s WAV.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "prompt": {
                            "type": "string",
                            "description": "Music style description (e.g. 'Pop music, upbeat, suitable for workout'). 10-300 characters.",
                            "minLength": 1,
                            "maxLength": MAX_MUSIC_PROMPT_CHARS,
                        },
                        "provider": {
                            "type": "string",
                            "description": f"Music provider: {', '.join(music_names)}. Default: {default_music}",
                            "enum": music_names,
                            "minLength": 1,
                            "maxLength": MAX_PROVIDER_NAME_CHARS,
                        },
                        "lyrics": {
                            "type": "string",
                            "description": "Optional lyrics with structure tags like [Verse], [Chorus], [Bridge]. Use \\n for line breaks. 10-600 characters. Note: google-lyria only generates instrumental music.",
                            "minLength": 1,
                            "maxLength": MAX_LYRICS_CHARS,
                        },
                        "output_directory": {
                            "type": "string",
                            "description": "Directory to save audio. Optional.",
                            "minLength": 1,
                            "maxLength": MAX_PATH_CHARS,
                        },
                    },
                    "required": ["prompt"],
                    "additionalProperties": False,
                },
            )
        )

    # STT tool (transcribe audio to text)
    gcp_project = os.getenv("GCP_PROJECT_ID", "")
    gcp_api_key = os.getenv("GEMINI_API_KEY", "") or os.getenv("GCP_API_KEY", "")
    if (gcp_project or gcp_api_key) and google_transcribe is not None:
        tools.append(
            types.Tool(
                name="transcribe_audio",
                description="Transcribe audio/video file to text with word-level timestamps using Google Chirp 2. Supports: mp3, wav, flac, ogg. Use for subtitle generation.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "audio_path": {
                            "type": "string",
                            "description": "Path to audio or video file to transcribe",
                            "minLength": 1,
                            "maxLength": MAX_PATH_CHARS,
                        },
                        "language_code": {
                            "type": "string",
                            "description": "Language code (e.g. en-US, cmn-CN, ja-JP). Default: en-US",
                            "default": "en-US",
                            "minLength": 1,
                            "maxLength": MAX_LANGUAGE_CODE_CHARS,
                        },
                    },
                    "required": ["audio_path"],
                    "additionalProperties": False,
                },
            )
        )

    return tools


@server.call_tool()
async def handle_call_tool(
    name: str, arguments: dict | None
) -> list[types.TextContent]:
    if not arguments:
        arguments = {}

    if name == "list_providers":
        lines = []
        providers = get_all_providers()
        if providers:
            lines.append("**Video Providers:**")
            for p in providers.values():
                model_info = ""
                if p.models:
                    default = p.default_model
                    model_info = f"\n    Default model: `{default}`, Available: {', '.join(f'`{m}`' for m in p.models.keys())}"
                lines.append(
                    f"  **{p.name}** - {p.description}\n    Free tier: {p.free_tier_info}{model_info}"
                )
        tts = get_all_tts()
        if tts:
            lines.append("\n**TTS Providers:**")
            for p in tts.values():
                lines.append(f"  **{p.name}** - {p.description}")
        music = get_all_music()
        if music:
            lines.append("\n**Music Providers:**")
            for p in music.values():
                lines.append(f"  **{p.name}** - {p.description}")
        if not lines:
            return [types.TextContent(type="text", text="No providers configured.")]
        return [types.TextContent(type="text", text="\n".join(lines))]

    if name == "generate_video":
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return [types.TextContent(type="text", text="Missing prompt")]
        if len(prompt) > MAX_PROMPT_CHARS:
            return [
                types.TextContent(type="text", text="prompt exceeds maximum length")
            ]

        requested_provider = arguments.get("provider")
        if requested_provider is not None and (
            not isinstance(requested_provider, str)
            or not requested_provider
            or len(requested_provider) > MAX_PROVIDER_NAME_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid provider")]
        provider_name = requested_provider or _default_provider_name()
        if not provider_name:
            return [
                types.TextContent(
                    type="text",
                    text="No providers configured. Set API keys in environment variables.",
                )
            ]

        provider = get_provider(provider_name)
        if not provider:
            available = ", ".join(get_all_providers().keys())
            return [
                types.TextContent(
                    type="text",
                    text=f"Unknown provider: {provider_name}. Available: {available}",
                )
            ]

        duration = arguments.get("duration", 5)
        aspect_ratio = arguments.get("aspect_ratio", "16:9")
        image_url = arguments.get("image_url")
        model = arguments.get("model")

        if (
            isinstance(duration, bool)
            or not isinstance(duration, int)
            or not 1 <= duration <= 10
        ):
            return [
                types.TextContent(
                    type="text", text="duration must be an integer from 1 to 10"
                )
            ]
        if aspect_ratio not in ASPECT_RATIOS:
            return [types.TextContent(type="text", text="Unsupported aspect_ratio")]
        if image_url is not None and (
            not isinstance(image_url, str)
            or not image_url
            or len(image_url) > MAX_PATH_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid image_url")]
        if model is not None and (
            not isinstance(model, str) or not model or len(model) > MAX_MODEL_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid model")]
        if model and provider.models and model not in provider.models:
            return [
                types.TextContent(
                    type="text", text=f"Unsupported model for {provider_name}: {model}"
                )
            ]

        try:
            result = await provider.generate(
                prompt,
                duration=duration,
                aspect_ratio=aspect_ratio,
                image_url=image_url,
                model=model,
            )
        except Exception as exc:
            return [
                types.TextContent(
                    type="text", text=f"Provider request failed: {type(exc).__name__}"
                )
            ]

        if result.status == "failed":
            error = str(result.error)[:MAX_ERROR_CHARS]
            return [types.TextContent(type="text", text=f"Failed: {error}")]

        task_id = result.task_id
        if (
            not isinstance(task_id, str)
            or not task_id
            or len(task_id) > MAX_TASK_ID_CHARS
        ):
            return [
                types.TextContent(
                    type="text", text="Provider returned an invalid task ID"
                )
            ]

        return [
            types.TextContent(
                type="text",
                text=f"Video generation submitted via **{provider_name}**.\nTask ID: `{task_id}`\nUse `query_video_status` with task_id=`{task_id}` and provider=`{provider_name}` to check status.",
            )
        ]

    if name == "query_video_status":
        task_id = arguments.get("task_id")
        provider_name = arguments.get("provider")
        output_dir = arguments.get("output_directory") or VIDEO_OUTPUT_DIR
        if (
            not isinstance(task_id, str)
            or not task_id
            or not isinstance(provider_name, str)
            or not provider_name
        ):
            return [types.TextContent(type="text", text="Missing task_id or provider")]
        if len(task_id) > MAX_TASK_ID_CHARS:
            return [
                types.TextContent(type="text", text="task_id exceeds maximum length")
            ]
        if len(provider_name) > MAX_PROVIDER_NAME_CHARS:
            return [
                types.TextContent(type="text", text="provider exceeds maximum length")
            ]
        if (
            not isinstance(output_dir, str)
            or not output_dir
            or len(output_dir) > MAX_PATH_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid output_directory")]

        provider = get_provider(provider_name)
        if not provider:
            return [
                types.TextContent(
                    type="text", text=f"Unknown provider: {provider_name}"
                )
            ]

        try:
            result = await provider.query(task_id)
        except Exception as exc:
            return [
                types.TextContent(
                    type="text", text=f"Provider request failed: {type(exc).__name__}"
                )
            ]

        if result.status == "processing":
            return [
                types.TextContent(
                    type="text",
                    text=f"Still processing (provider: {provider_name}, task: {task_id}). Try again in 30 seconds.",
                )
            ]

        if result.status == "failed":
            error = str(result.error)[:MAX_ERROR_CHARS]
            return [types.TextContent(type="text", text=f"Failed: {error}")]

        # Success
        video_url = result.video_url or ""
        if not isinstance(video_url, str) or len(video_url) > MAX_PATH_CHARS:
            return [
                types.TextContent(
                    type="text", text="Provider returned an invalid video URL"
                )
            ]
        is_local_file = video_url.startswith("/") or video_url.startswith(".")
        results = []

        if is_local_file:
            results.append(
                types.TextContent(
                    type="text", text=f"Video ready!\nSaved to: {video_url}"
                )
            )
        else:
            results.append(
                types.TextContent(type="text", text=f"Video ready!\nURL: {video_url}")
            )
            if video_url:
                filepath = await _try_download(video_url, output_dir, provider_name)
                if filepath:
                    results.append(
                        types.TextContent(
                            type="text", text=f"Downloaded to: {filepath}"
                        )
                    )
                else:
                    results.append(
                        types.TextContent(
                            type="text",
                            text="Auto-download failed. Use the URL above to download manually.",
                        )
                    )

        return results

    if name == "generate_speech":
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            return [types.TextContent(type="text", text="Missing text")]
        if len(text) > MAX_TEXT_CHARS:
            return [types.TextContent(type="text", text="text exceeds maximum length")]

        tts_providers = get_all_tts()
        if not tts_providers:
            return [
                types.TextContent(
                    type="text",
                    text="No TTS providers configured. Set MINIMAX_API_KEY or GCP_PROJECT_ID.",
                )
            ]

        requested_provider = arguments.get("provider")
        if requested_provider is not None and (
            not isinstance(requested_provider, str)
            or not requested_provider
            or len(requested_provider) > MAX_PROVIDER_NAME_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid TTS provider")]
        provider_name = requested_provider or list(tts_providers.keys())[0]
        provider = tts_providers.get(provider_name)
        if not provider:
            return [
                types.TextContent(
                    type="text",
                    text=f"Unknown TTS provider: {provider_name}. Available: {', '.join(tts_providers.keys())}",
                )
            ]

        voice_id = arguments.get("voice_id")
        speed = arguments.get("speed", 1.0)
        output_dir = arguments.get("output_directory") or VIDEO_OUTPUT_DIR
        if voice_id is not None and (
            not isinstance(voice_id, str)
            or not voice_id
            or len(voice_id) > MAX_VOICE_ID_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid voice_id")]
        if (
            isinstance(speed, bool)
            or not isinstance(speed, (int, float))
            or not 0.5 <= speed <= 2.0
        ):
            return [
                types.TextContent(type="text", text="speed must be from 0.5 to 2.0")
            ]
        if (
            not isinstance(output_dir, str)
            or not output_dir
            or len(output_dir) > MAX_PATH_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid output_directory")]

        try:
            result = await provider.speak(text, voice_id=voice_id, speed=speed)
        except Exception as exc:
            return [
                types.TextContent(
                    type="text", text=f"TTS request failed: {type(exc).__name__}"
                )
            ]

        if result.status == "failed":
            error = str(result.error)[:MAX_ERROR_CHARS]
            return [types.TextContent(type="text", text=f"TTS failed: {error}")]

        ext = "wav" if provider_name == "google-lyria" else "mp3"
        results = []

        if result.audio_url:
            audio_url = result.audio_url
            if not isinstance(audio_url, str) or len(audio_url) > MAX_PATH_CHARS:
                return [
                    types.TextContent(
                        type="text", text="Provider returned an invalid audio URL"
                    )
                ]
            results.append(
                types.TextContent(type="text", text=f"Audio URL: {audio_url}")
            )
            filepath = await _try_download(
                audio_url, output_dir, provider_name, ext=ext
            )
            if filepath:
                results.append(
                    types.TextContent(type="text", text=f"Saved to: {filepath}")
                )
        elif result.audio_data:
            try:
                filepath = _save_audio_bytes(
                    result.audio_data, output_dir, provider_name, ext=ext
                )
            except Exception as exc:
                return [
                    types.TextContent(
                        type="text",
                        text=f"Audio save failed: {type(exc).__name__}",
                    )
                ]
            results.append(types.TextContent(type="text", text=f"Saved to: {filepath}"))

        return results or [types.TextContent(type="text", text="No audio generated")]

    if name == "generate_music":
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return [types.TextContent(type="text", text="Missing prompt")]
        if len(prompt) > MAX_MUSIC_PROMPT_CHARS:
            return [
                types.TextContent(type="text", text="prompt exceeds maximum length")
            ]

        music_providers = get_all_music()
        if not music_providers:
            return [
                types.TextContent(
                    type="text",
                    text="No music providers configured. Set MINIMAX_API_KEY or GCP_PROJECT_ID.",
                )
            ]

        requested_provider = arguments.get("provider")
        if requested_provider is not None and (
            not isinstance(requested_provider, str)
            or not requested_provider
            or len(requested_provider) > MAX_PROVIDER_NAME_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid music provider")]
        provider_name = requested_provider or list(music_providers.keys())[0]
        provider = music_providers.get(provider_name)
        if not provider:
            return [
                types.TextContent(
                    type="text",
                    text=f"Unknown music provider: {provider_name}. Available: {', '.join(music_providers.keys())}",
                )
            ]

        lyrics = arguments.get("lyrics")
        output_dir = arguments.get("output_directory") or VIDEO_OUTPUT_DIR
        if lyrics is not None and (
            not isinstance(lyrics, str) or not lyrics or len(lyrics) > MAX_LYRICS_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid lyrics")]
        if (
            not isinstance(output_dir, str)
            or not output_dir
            or len(output_dir) > MAX_PATH_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid output_directory")]

        try:
            result = await provider.generate(prompt, lyrics=lyrics)
        except Exception as exc:
            return [
                types.TextContent(
                    type="text", text=f"Music request failed: {type(exc).__name__}"
                )
            ]

        if result.status == "failed":
            error = str(result.error)[:MAX_ERROR_CHARS]
            return [
                types.TextContent(type="text", text=f"Music generation failed: {error}")
            ]

        ext = "wav" if provider_name == "google-lyria" else "mp3"
        results = []

        if result.audio_url:
            audio_url = result.audio_url
            if not isinstance(audio_url, str) or len(audio_url) > MAX_PATH_CHARS:
                return [
                    types.TextContent(
                        type="text", text="Provider returned an invalid audio URL"
                    )
                ]
            results.append(
                types.TextContent(type="text", text=f"Music URL: {audio_url}")
            )
            filepath = await _try_download(
                audio_url, output_dir, provider_name, ext=ext
            )
            if filepath:
                results.append(
                    types.TextContent(type="text", text=f"Saved to: {filepath}")
                )
        elif result.audio_data:
            try:
                filepath = _save_audio_bytes(
                    result.audio_data, output_dir, provider_name, ext=ext
                )
            except Exception as exc:
                return [
                    types.TextContent(
                        type="text",
                        text=f"Audio save failed: {type(exc).__name__}",
                    )
                ]
            results.append(types.TextContent(type="text", text=f"Saved to: {filepath}"))

        return results or [types.TextContent(type="text", text="No music generated")]

    if name == "transcribe_audio":
        audio_path = arguments.get("audio_path")
        if not isinstance(audio_path, str) or not audio_path:
            return [types.TextContent(type="text", text="Missing audio_path")]
        if len(audio_path) > MAX_PATH_CHARS:
            return [
                types.TextContent(type="text", text="audio_path exceeds maximum length")
            ]

        if google_transcribe is None:
            return [
                types.TextContent(
                    type="text", text="STT not available. Install --extra gcp."
                )
            ]

        language_code = arguments.get("language_code", "en-US")
        if (
            not isinstance(language_code, str)
            or not language_code
            or len(language_code) > MAX_LANGUAGE_CODE_CHARS
        ):
            return [types.TextContent(type="text", text="Invalid language_code")]
        try:
            result = await google_transcribe(audio_path, language_code=language_code)
        except Exception as exc:
            return [
                types.TextContent(
                    type="text", text=f"Transcription failed: {type(exc).__name__}"
                )
            ]

        if result["error"]:
            error = str(result["error"])[:MAX_ERROR_CHARS]
            return [
                types.TextContent(type="text", text=f"Transcription failed: {error}")
            ]

        lines = [f"**Transcript:**\n{result['transcript']}"]
        if result["words"]:
            lines.append(
                f"\n**Words ({len(result['words'])} total, with timestamps):**"
            )
            # Show first/last few words as preview
            words = result["words"]
            preview = words[:5]
            for w in preview:
                lines.append(f"  [{w['start']:.1f}s-{w['end']:.1f}s] {w['word']}")
            if len(words) > 5:
                lines.append(f"  ... ({len(words) - 5} more words)")

        return [types.TextContent(type="text", text="\n".join(lines))]

    return [types.TextContent(type="text", text="Unknown tool")]


async def main():
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="mcp-video-gen",
                server_version="1.3.1",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
