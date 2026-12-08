import array
import functools
import io
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.request
import wave
from pathlib import Path
from typing import Literal, Optional

import modal

# Mặc định False để hỗ trợ CORS * từ trình duyệt web (OPTIONS preflight không bị chặn ở tầng Modal Proxy Auth)
REQUIRE_PROXY_AUTH = os.environ.get("MODAL_REQUIRE_PROXY_AUTH", "false").lower() in ("true", "1", "yes")
MODAL_SECRET_NAME = os.environ.get("MODAL_SECRET_NAME", "").strip()
FORCE_REBUILD_IMAGE = os.environ.get("MODAL_FORCE_BUILD", "false").lower() in ("true", "1", "yes")
AUDIOCPP_IMAGE = os.environ.get("AUDIOCPP_IMAGE", "ghcr.io/0xshug0/audio.cpp:full-cpu")
_modal_secrets = [modal.Secret.from_name(MODAL_SECRET_NAME)] if MODAL_SECRET_NAME else []

BACKEND_PCM_SR = 48000
BACKEND_PCM_CHANNELS = 2
BACKEND_PCM_BYTES_PER_SEC = BACKEND_PCM_SR * BACKEND_PCM_CHANNELS * 2


class StreamPcmConverter:
    """Chuyển đổi luồng s16le PCM từ audio.cpp (48kHz stereo) sang target_sr/target_channels."""

    def __init__(
        self,
        target_sr: int = 24000,
        target_channels: int = 1,
        src_sr: int = BACKEND_PCM_SR,
        src_channels: int = BACKEND_PCM_CHANNELS,
    ):
        self.target_sr = target_sr
        self.target_channels = target_channels
        self.src_sr = src_sr
        self.src_channels = src_channels
        self._buf = bytearray()
        self._pos = 0.0
        self._last_frame: list[int] = []
        self._has_last = False

    def process(self, chunk: bytes) -> bytes:
        if chunk:
            self._buf.extend(chunk)
        in_frame_bytes = self.src_channels * 2

        if self.target_sr == self.src_sr and self.target_channels == self.src_channels:
            usable = (len(self._buf) // in_frame_bytes) * in_frame_bytes
            if usable == 0:
                return b""
            out_bytes = bytes(self._buf[:usable])
            del self._buf[:usable]
            return out_bytes

        if self.target_channels == 1 and self.src_channels == 2 and self.src_sr % self.target_sr == 0:
            factor = self.src_sr // self.target_sr
            block_bytes = factor * in_frame_bytes
            usable = (len(self._buf) // block_bytes) * block_bytes
            if usable == 0:
                return b""
            raw = bytes(self._buf[:usable])
            del self._buf[:usable]
            arr = array.array("h")
            arr.frombytes(raw)
            if sys.byteorder != "little":
                arr.byteswap()
            if factor == 1:
                out_arr = array.array("h", ((arr[i] + arr[i + 1]) >> 1 for i in range(0, len(arr), 2)))
            elif factor == 2:
                out_arr = array.array(
                    "h",
                    ((arr[i] + arr[i + 1] + arr[i + 2] + arr[i + 3]) >> 2 for i in range(0, len(arr), 4)),
                )
            else:
                step = 2 * factor
                out_arr = array.array(
                    "h",
                    (sum(arr[i : i + step]) // step for i in range(0, len(arr), step)),
                )
            if sys.byteorder != "little":
                out_arr.byteswap()
            return out_arr.tobytes()

        usable = (len(self._buf) // in_frame_bytes) * in_frame_bytes
        if usable == 0:
            return b""
        raw = bytes(self._buf[:usable])
        del self._buf[:usable]
        arr = array.array("h")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()

        if self.src_channels == 2 and self.target_channels == 1:
            frames = [(arr[i] + arr[i + 1]) >> 1 for i in range(0, len(arr), 2)]
            out_ch = 1
        else:
            frames = list(arr)
            out_ch = self.src_channels

        n_in = len(frames) // out_ch
        if n_in == 0:
            return b""

        if self._has_last:
            combined = self._last_frame + frames
            total_frames = n_in + 1
        else:
            combined = frames
            total_frames = n_in

        step_ratio = self.src_sr / float(self.target_sr)
        out_samples: list[int] = []
        while self._pos < total_frames - 1:
            idx = int(self._pos)
            frac = self._pos - idx
            base0 = idx * out_ch
            base1 = base0 + out_ch
            for c in range(out_ch):
                val = int(round(combined[base0 + c] * (1.0 - frac) + combined[base1 + c] * frac))
                if val < -32768:
                    val = -32768
                elif val > 32767:
                    val = 32767
                out_samples.append(val)
            self._pos += step_ratio

        self._pos -= total_frames - 1
        self._last_frame = frames[-out_ch:]
        self._has_last = True

        out_arr = array.array("h", out_samples)
        if sys.byteorder != "little":
            out_arr.byteswap()
        return out_arr.tobytes()


def make_streaming_wav_header(
    sample_rate: int = BACKEND_PCM_SR,
    channels: int = BACKEND_PCM_CHANNELS,
    bits_per_sample: int = 16,
) -> bytes:
    """Tạo header WAV 44-byte với kích thước 0xFFFFFFFF cho HTTP streaming."""
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        0xFFFFFFFF,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        0xFFFFFFFF,
    )


def get_wav_duration_seconds(wav_bytes: bytes) -> float:
    """Đọc thời lượng WAV (giây) từ header."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            sr = w.getframerate()
            return w.getnframes() / float(sr) if sr > 0 else 0.0
    except Exception:
        return 0.0


def log_tts_metrics(
    mode: str,
    voice_id: str,
    fmt: str,
    sr: int,
    chars: int,
    chunks: int,
    audio_dur_s: float,
    g2p_ms: float,
    infer_ms: float,
    transcode_ms: float,
    ttfa_ms: float,
    total_ms: float,
) -> tuple[float, float]:
    rtf = (total_ms / 1000.0) / audio_dur_s if audio_dur_s > 0 else 0.0
    rtf_infer = (infer_ms / 1000.0) / audio_dur_s if audio_dur_s > 0 else 0.0
    print(
        f"[TTS] mode={mode} voice={voice_id} fmt={fmt} sr={sr} chars={chars} chunks={chunks} "
        f"audio={audio_dur_s:.2f}s g2p={g2p_ms:.1f}ms infer={infer_ms:.1f}ms "
        f"transcode={transcode_ms:.1f}ms ttfa={ttfa_ms:.1f}ms total={total_ms:.1f}ms "
        f"rtf_infer={rtf_infer:.3f} rtf={rtf:.3f}",
        flush=True,
    )
    return rtf, rtf_infer

# =====================================================================
# 1. CẤU HÌNH IMAGE CONTAINER DỰA TRÊN AUDIO.CPP DOCKER
# =====================================================================

def get_server_config():
    """Tạo cấu hình server.json cho audiocpp_server với preset Minh Quân Pro chuẩn mặc định."""
    return {
        "host": "127.0.0.1",
        "port": 8080,
        "backend": "cpu",
        "threads": 4,
        "models": [
            {
                "id": "vieneu-v3-turbo",
                "family": "vieneu_v3_turbo",
                "path": "/app/models/VieNeu-TTS-v3-Turbo/model.gguf",
                "task": "tts",
                "mode": "streaming",
                "default_request_options": {
                    "reference_codes_file": "/app/voices/minh_quan_pro/ref_codes.txt",
                    "speaker_embedding_file": "/app/voices/minh_quan_pro/speaker.emb.txt",
                    "text_chunk_size": 512,
                },
            }
        ],
    }


def download_models_and_setup():
    """Hàm chạy 1 lần lúc build Modal image để tải trọng số GGUF và sinh server.json."""
    model_dir = Path("/app/models/VieNeu-TTS-v3-Turbo")
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "speech_tokenizer").mkdir(parents=True, exist_ok=True)

    base_url = "https://huggingface.co/pnnbao-ump/VieNeu-TTS-v3-Turbo/resolve/main"
    files = [
        ("model.gguf", f"{base_url}/gguf/vieneu-v3-turbo-q8_0.gguf"),
        ("config.json", f"{base_url}/config.json"),
        ("tokenizer.json", f"{base_url}/tokenizer.json"),
        ("tokenizer_config.json", f"{base_url}/tokenizer_config.json"),
        ("special_tokens_map.json", f"{base_url}/special_tokens_map.json"),
    ]

    for fname, url in files:
        dest = model_dir / fname
        if not dest.exists():
            print(f"⏳ Đang tải {fname} từ {url}...")
            urllib.request.urlretrieve(url, dest)
            print(f"✅ Đã tải xong {fname} ({dest.stat().st_size} bytes)")

    # Tạo cấu hình server.json cho audiocpp_server
    config_path = Path("/app/server.json")
    config_path.write_text(json.dumps(get_server_config(), indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"✅ Đã tạo cấu hình server tại {config_path}")


image = (
    modal.Image.from_registry(AUDIOCPP_IMAGE, add_python="3.11", force_build=FORCE_REBUILD_IMAGE)
    .dockerfile_commands("ENTRYPOINT []")
    .apt_install("curl", "ffmpeg", "ca-certificates")
    .pip_install(
        "fastapi[standard]",
        "httpx",
        "sea-g2p>=0.10.0",
    )
    .add_local_dir("preset_voices", "/app/voices", copy=True)
    .add_local_file("webui.py", "/app/webui.py", copy=True)
    .run_function(download_models_and_setup)
)

app = modal.App("vieneu-tts-v3-turbo", image=image)

# =====================================================================
# 2. XỬ LÝ PHIÊN ÂM TIẾNG VIỆT (G2P PHONEMIZER)
# =====================================================================

_EMOTION_TAG_TO_K = {
    "chuckle": 1, "cười": 1, "cuoi": 1,
    "sigh": 2, "thở dài": 2, "tho dai": 2,
    "clear throat": 3, "hắng giọng": 3, "hang giong": 3,
}
_EMOTION_SPLIT_RE = re.compile(r"(\[[^\]]+\]|<\|emotion_\d+\|>)")
_pipeline = None


def get_pipeline():
    global _pipeline
    if _pipeline is None:
        from sea_g2p import SEAPipeline
        _pipeline = SEAPipeline(lang="vi")
    return _pipeline


def _emotion_tag_token(tag: str) -> Optional[str]:
    t = tag.strip()
    if t.startswith("<|"):
        return t
    inner = t[1:-1].strip().lower()
    k = _EMOTION_TAG_TO_K.get(inner)
    return f"<|emotion_{k}|>" if k is not None else None


def normalize_text_for_tts(text: str) -> str:
    """
    Chuẩn hóa văn bản tiếng Việt trước khi đưa vào mô hình TTS:
    - Loại bỏ ký tự tàng hình (zero-width characters: \\u200b, \\ufeff, etc.)
    - Chuẩn hóa khoảng trắng ngang dư thừa
    - Thay thế các dấu ngắt lơ lửng ở cuối văn bản hoặc trước dòng ngắt đoạn
      (như dấu phẩy, hai chấm, chấm phẩy, gạch ngang) bằng dấu chấm để tránh
      mô hình tự hồi quy bị lặp từ (hallucination / looping) hoặc treo giọng.
    - Đảm bảo câu luôn kết thúc bằng dấu câu dứt khoát (. ! ? …).
    """
    if not text:
        return ""
    text = re.sub(r"[\u200b\u200c\u200d\ufeff\u2060]", "", text)
    text = re.sub(r"[ \t]+", " ", text).strip()
    text = re.sub(r"[,;:\-–—~]+(\s*\n\s*\n|$)", r".\1", text).strip()
    if text and not any(text.endswith(p) for p in ".!?…"):
        text += "."
    return text


@functools.lru_cache(maxsize=1024)
def phonemize_vietnamese(text: str) -> str:
    """Chuyển đổi văn bản tiếng Việt sang chuỗi âm vị IPA mà mô hình VieNeu-TTS yêu cầu."""
    text = normalize_text_for_tts(text)
    if not text:
        return ""

    pipeline = get_pipeline()
    tokens = _EMOTION_SPLIT_RE.split(text)
    if len(tokens) == 1:
        res = pipeline.run(text, punc_norm=True).strip()
    else:
        parts = []
        for token in tokens:
            if not token:
                continue
            em_tok = _emotion_tag_token(token)
            if em_tok is not None:
                parts.append(em_tok)
            else:
                ph = pipeline.run(token, punc_norm=False).strip()
                if ph:
                    parts.append(ph)
        res = " ".join(parts).strip()

    # Chuẩn hóa chuỗi âm vị IPA:
    # 1. Loại bỏ các dấu phẩy, chấm phẩy, hai chấm, gạch ngang lơ lửng ở cuối chuỗi âm vị
    res = re.sub(r"[,;:\-–—~\s]+$", "", res).strip()
    # 2. Đảm bảo âm vị kết thúc bằng dấu ngắt câu dứt khoát (. ! ? …)
    if res and not any(res.endswith(p) for p in ".!?…"):
        res += "."
    return res


# =====================================================================
# 3. SERVICE SERVERLESS KÈM TIẾN TRÌNH C++ VÀ FASTAPI PROXY
# =====================================================================

@app.cls(
    cpu=2.0,
    memory=2048,
    scaledown_window=60,
    secrets=_modal_secrets,
)
class AudioCppService:
    proc: Optional[subprocess.Popen] = None

    @modal.enter()
    def start_server(self):
        """Khởi động tiến trình audiocpp_server ngầm trên cổng nội bộ 8080."""
        import shutil
        import httpx

        if AudioCppService.proc is None or AudioCppService.proc.poll() is not None:
            # Đảm bảo /app/server.json luôn khớp cấu hình chuẩn mới nhất
            try:
                Path("/app/server.json").write_text(
                    json.dumps(get_server_config(), indent=2, ensure_ascii=False),
                    encoding="utf-8"
                )
            except Exception as e:
                print(f"⚠️ Cảnh báo ghi /app/server.json: {e}")

            print("🚀 Đang khởi động audiocpp_server subprocess...")
            server_bin = shutil.which("audiocpp_server") or ("/app/audiocpp_server" if Path("/app/audiocpp_server").exists() else None)
            if server_bin:
                args = [server_bin, "--config", "/app/server.json", "--backend", "cpu"]
            elif Path("/app/entrypoint.sh").exists():
                args = ["/app/entrypoint.sh", "server", "--config", "/app/server.json", "--backend", "cpu"]
            else:
                args = ["audiocpp_server", "--config", "/app/server.json", "--backend", "cpu"]

            print(f"🚀 Chạy lệnh backend: {' '.join(args)}")
            AudioCppService.proc = subprocess.Popen(
                args,
                cwd="/app",
            )

            # Polling kiểm tra health check
            for _ in range(40):
                exit_code = AudioCppService.proc.poll()
                if exit_code is not None:
                    print(f"❌ audiocpp_server đã dừng với exit code {exit_code}")
                    break
                try:
                    res = httpx.get("http://127.0.0.1:8080/health", timeout=1.0)
                    if res.status_code == 200:
                        print("✅ audiocpp_server C++ đã sẵn sàng phục vụ trên cổng nội bộ 8080!")
                        return
                except Exception:
                    pass
                time.sleep(0.5)
            print("⚠️ Cảnh báo: audiocpp_server chưa phản hồi healthcheck kịp thời, tiếp tục tiến trình...")

    @modal.asgi_app(requires_proxy_auth=REQUIRE_PROXY_AUTH)
    def web_app(self):
        import base64
        import secrets
        from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Security, status
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.responses import HTMLResponse, Response, StreamingResponse
        from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
        import httpx
        from pydantic import BaseModel

        from webui import get_webui_html

        web = FastAPI(
            title="VieNeu-TTS v3 Turbo (audio.cpp GGUF) OpenAI API",
            version="2.0.0",
            description="Serverless OpenAI-compatible Text-To-Speech API on Modal with full CORS * support",
        )

        web.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_origin_regex=".*",
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["*"],
            max_age=86400,
        )

        @web.options("/{rest_of_path:path}")
        async def preflight_options_handler(rest_of_path: str):
            return Response(status_code=200)

        EXPECTED_API_KEY = os.environ.get("API_KEY", "").strip()
        security = HTTPBearer(auto_error=False)

        def verify_api_key(credentials: Optional[HTTPAuthorizationCredentials] = Security(security)):
            # Bỏ qua xác thực nội bộ nếu đã bật Modal Proxy Auth ở tầng Edge hoặc không cấu hình API_KEY
            if REQUIRE_PROXY_AUTH or not EXPECTED_API_KEY:
                return
            if (
                credentials is None
                or credentials.scheme.lower() != "bearer"
                or not secrets.compare_digest(credentials.credentials, EXPECTED_API_KEY)
            ):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={
                        "error": {
                            "message": "Incorrect API key provided. Pass 'Authorization: Bearer <API_KEY>'.",
                            "type": "invalid_request_error",
                            "param": None,
                            "code": "invalid_api_key",
                        }
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )

        v1_router = APIRouter(prefix="/v1", dependencies=[Depends(verify_api_key)])

        VOICES_DIR = Path("/app/voices")
        if not VOICES_DIR.exists() or not (VOICES_DIR / "manifest.json").exists():
            local_voices = Path(__file__).parent / "preset_voices"
            if local_voices.exists() and (local_voices / "manifest.json").exists():
                VOICES_DIR = local_voices

        DEFAULT_VOICE = "minh_quan_pro"
        VOICE_CATALOG: dict[str, dict] = {}
        VOICE_LIST: list[dict] = []

        OPENAI_VOICE_ALIASES = {
            "alloy": "minh_quan_pro",
            "echo": "minh_quan_pro",
            "fable": "minh_quan_pro",
            "onyx": "minh_quan_pro",
            "nova": "ngoc_huyen",
            "shimmer": "ngoc_huyen",
            "ash": "anh_khoi",
            "ballad": "thien_tam_duc",
            "coral": "mai_anh",
            "sage": "quang_son",
            "verse": "thuy_dung",
        }

        def load_voice_catalog():
            nonlocal DEFAULT_VOICE
            manifest_path = VOICES_DIR / "manifest.json"
            if not manifest_path.exists():
                return
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                DEFAULT_VOICE = manifest.get("default", "minh_quan_pro")
                VOICE_CATALOG.clear()
                VOICE_LIST.clear()
                for v in manifest.get("voices", []):
                    vid = v["id"]
                    vdir = VOICES_DIR / vid
                    meta = {
                        "id": vid,
                        "name": v.get("name", vid),
                        "label": v.get("label", vid),
                        "codes_file": str(vdir / "ref_codes.txt"),
                        "emb_file": str(vdir / "speaker.emb.txt"),
                    }
                    VOICE_CATALOG[vid.lower()] = meta
                    VOICE_CATALOG[v.get("name", "").lower()] = meta
                    VOICE_LIST.append(meta)
            except Exception as e:
                print(f"⚠️ Error loading voice catalog from {manifest_path}: {e}")

        load_voice_catalog()

        def resolve_voice_meta(voice_input: Optional[str]) -> dict:
            if not voice_input:
                return VOICE_CATALOG.get(DEFAULT_VOICE.lower()) or (VOICE_LIST[0] if VOICE_LIST else {})
            v_clean = voice_input.strip().lower()
            if v_clean in OPENAI_VOICE_ALIASES:
                v_clean = OPENAI_VOICE_ALIASES[v_clean]
            if v_clean in VOICE_CATALOG:
                return VOICE_CATALOG[v_clean]
            for key, meta in VOICE_CATALOG.items():
                if key == v_clean or key.replace("_", " ") == v_clean.replace("_", " "):
                    return meta
            return VOICE_CATALOG.get(DEFAULT_VOICE.lower()) or (VOICE_LIST[0] if VOICE_LIST else {})

        AVAILABLE_MODELS = [
            {"id": "vieneu-v3-turbo", "object": "model", "created": 1740000000, "owned_by": "pnnbao-ump"},
            {"id": "gpt-4o-mini-tts", "object": "model", "created": 1740000000, "owned_by": "openai-compatible"},
            {"id": "tts-1", "object": "model", "created": 1740000000, "owned_by": "openai-compatible"},
            {"id": "tts-1-hd", "object": "model", "created": 1740000000, "owned_by": "openai-compatible"},
        ]

        class SpeechRequest(BaseModel):
            model: str = "vieneu-v3-turbo"
            input: str
            voice: Optional[str] = DEFAULT_VOICE
            response_format: Optional[Literal["mp3", "opus", "aac", "flac", "wav", "pcm"]] = "wav"
            stream_format: Optional[Literal["sse", "audio"]] = None
            speed: Optional[float] = 1.0
            stream: bool = False
            sample_rate: Optional[int] = 24000
            # Extra fields from various UI clients (e.g. epub-to-audio)
            max_chars: Optional[int] = None
            temperature: Optional[float] = None
            top_k: Optional[int] = None
            top_p: Optional[float] = None
            repetition_penalty: Optional[float] = None
            options: Optional[dict] = None

        class PhonemizeRequest(BaseModel):
            input: str

        def transcode_audio(wav_data: bytes, fmt: str, sample_rate: int = 24000, channels: int = 1) -> tuple[bytes, str]:
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", "pipe:0"]
            if sample_rate:
                cmd.extend(["-ar", str(sample_rate)])
            if channels:
                cmd.extend(["-ac", str(channels)])

            mime_map = {
                "pcm": ("s16le", "audio/pcm", ["-acodec", "pcm_s16le"]),
                "mp3": ("mp3", "audio/mpeg", []),
                "opus": ("opus", "audio/opus", []),
                "aac": ("adts", "audio/aac", []),
                "flac": ("flac", "audio/flac", []),
                "wav": ("wav", "audio/wav", []),
            }
            ffmpeg_fmt, mime_type, extra_args = mime_map.get(fmt, ("wav", "audio/wav", []))
            cmd.extend(extra_args)
            cmd.extend(["-f", ffmpeg_fmt, "pipe:1"])

            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out_bytes, err = proc.communicate(input=wav_data)
            if proc.returncode != 0:
                print(f"⚠️ FFmpeg transcode warning: {err.decode('utf-8')}")
                return wav_data, "audio/wav"
            return out_bytes, mime_type

        @web.get("/ui", response_class=HTMLResponse)
        def ui_page():
            return HTMLResponse(content=get_webui_html(api_key_enabled=bool(EXPECTED_API_KEY), default_voice=DEFAULT_VOICE))

        @web.get("/health")
        def health():
            auth_enabled = bool(REQUIRE_PROXY_AUTH or EXPECTED_API_KEY)
            if REQUIRE_PROXY_AUTH:
                auth_provider = "Modal Proxy Auth"
            elif EXPECTED_API_KEY:
                auth_provider = "API Key (Bearer)"
            else:
                auth_provider = "None (Public CORS *)"

            return {
                "status": "ok",
                "engine": "audio.cpp C++ Runtime (GGUF)",
                "model": "pnnbao-ump/VieNeu-TTS-v3-Turbo-GGUF",
                "default_voice": DEFAULT_VOICE,
                "total_voices": len(VOICE_LIST),
                "auth_enabled": auth_enabled,
                "auth_provider": auth_provider,
                "cors": "*",
                "streaming": True,
                "endpoints": ["/v1/models", "/v1/audio/voices", "/v1/audio/speech", "/v1/audio/phonemize"],
            }

        @web.get("/")
        def root(request: Request):
            accept = request.headers.get("accept", "").lower()
            if "text/html" in accept:
                return HTMLResponse(content=get_webui_html(api_key_enabled=bool(EXPECTED_API_KEY), default_voice=DEFAULT_VOICE))
            return health()

        @v1_router.get("/models")
        def list_models():
            return {"object": "list", "data": AVAILABLE_MODELS}

        @v1_router.get("/audio/voices")
        @v1_router.get("/voices")
        def list_voices():
            return {
                "object": "list",
                "default": DEFAULT_VOICE,
                "total": len(VOICE_LIST),
                "voices": VOICE_LIST,
                "data": [{**v, "object": "voice"} for v in VOICE_LIST],
            }

        @v1_router.api_route("/audio/phonemize", methods=["GET", "POST"])
        def phonemize_endpoint(req: Optional[PhonemizeRequest] = None, text: Optional[str] = None):
            input_text = ""
            if req and req.input:
                input_text = req.input.strip()
            elif text:
                input_text = text.strip()
            if not input_text:
                raise HTTPException(status_code=400, detail="Text input cannot be empty.")
            return {
                "input": input_text,
                "phonemes": phonemize_vietnamese(input_text),
            }

        @v1_router.post("/audio/speech")
        async def create_speech(req: SpeechRequest, request: Request):
            text = req.input.strip()
            if not text:
                raise HTTPException(status_code=400, detail="Text input cannot be empty.")

            t_start = time.perf_counter()
            voice_meta = resolve_voice_meta(req.voice)
            voice_id = voice_meta.get("id", DEFAULT_VOICE) if voice_meta else DEFAULT_VOICE

            # Chuyển đổi text tiếng Việt tự nhiên sang chuỗi âm vị IPA
            ipa_text = phonemize_vietnamese(text)
            g2p_ms = (time.perf_counter() - t_start) * 1000.0

            chunk_size = 512
            if req.max_chars and req.max_chars > 0:
                chunk_size = req.max_chars
            if req.options and "text_chunk_size" in req.options:
                try:
                    chunk_size = int(req.options["text_chunk_size"])
                except Exception:
                    pass

            backend_payload = {
                "model": "vieneu-v3-turbo",
                "input": ipa_text,
                "options": {
                    "text_chunk_size": chunk_size,
                },
            }

            if voice_meta and "codes_file" in voice_meta and "emb_file" in voice_meta:
                backend_payload["options"]["reference_codes_file"] = voice_meta["codes_file"]
                backend_payload["options"]["speaker_embedding_file"] = voice_meta["emb_file"]

            if req.temperature is not None:
                backend_payload["options"]["temperature"] = req.temperature
            if req.top_k is not None:
                backend_payload["options"]["top_k"] = req.top_k
            if req.top_p is not None:
                backend_payload["options"]["top_p"] = req.top_p
            if req.repetition_penalty is not None:
                backend_payload["options"]["repetition_penalty"] = req.repetition_penalty
            if req.options and isinstance(req.options, dict):
                for k, v in req.options.items():
                    if k not in backend_payload["options"]:
                        backend_payload["options"][k] = v

            if req.speed and abs(req.speed - 1.0) > 1e-3:
                backend_payload["speed"] = req.speed

            accept_header = request.headers.get("accept", "").lower()
            is_sse = (req.stream_format == "sse") or ("text/event-stream" in accept_header)
            is_audio_stream = (not is_sse) and (req.stream_format == "audio" or req.stream)
            target_sr = int(req.sample_rate or 24000)
            fmt = (req.response_format or "wav").lower()
            can_true_stream_audio = is_audio_stream and fmt in ("pcm", "wav")

            # 1. True real-time SSE streaming từ audio.cpp (PR #1515)
            if is_sse:
                stream_payload = {
                    **backend_payload,
                    "stream": True,
                    "stream_format": "audio",
                    "response_format": "pcm",
                }
                client = httpx.AsyncClient(timeout=120.0)
                try:
                    req_obj = client.build_request(
                        "POST", "http://127.0.0.1:8080/v1/audio/speech", json=stream_payload
                    )
                    resp = await client.send(req_obj, stream=True)
                except Exception as e:
                    await client.aclose()
                    raise HTTPException(status_code=500, detail=f"Không thể kết nối đến audio.cpp server: {str(e)}")

                if resp.status_code != 200:
                    err_text = (await resp.aread()).decode("utf-8", errors="replace")
                    await resp.aclose()
                    await client.aclose()
                    raise HTTPException(status_code=resp.status_code, detail=err_text)

                async def sse_generator():
                    converter = StreamPcmConverter(target_sr=target_sr, target_channels=1)
                    input_tokens = max(1, len(text.split()))
                    output_tokens = 0
                    total_in_bytes = 0
                    chunks = 0
                    t_first_audio: Optional[float] = None
                    try:
                        async for raw_chunk in resp.aiter_raw():
                            if not raw_chunk:
                                continue
                            total_in_bytes += len(raw_chunk)
                            pcm_chunk = converter.process(raw_chunk)
                            if not pcm_chunk:
                                continue
                            if t_first_audio is None:
                                t_first_audio = time.perf_counter()
                            chunks += 1
                            b64_audio = base64.b64encode(pcm_chunk).decode("ascii")
                            output_tokens += max(1, int(len(pcm_chunk) / max(1, target_sr // 50)))
                            delta_payload = {
                                "type": "speech.audio.delta",
                                "audio": b64_audio,
                            }
                            yield f"event: speech.audio.delta\ndata: {json.dumps(delta_payload)}\n\n"

                        total_ms = (time.perf_counter() - t_start) * 1000.0
                        ttfa_ms = ((t_first_audio - t_start) * 1000.0) if t_first_audio is not None else total_ms
                        audio_dur_s = total_in_bytes / float(BACKEND_PCM_BYTES_PER_SEC)
                        infer_ms = max(0.0, total_ms - g2p_ms)
                        rtf, _ = log_tts_metrics(
                            mode="stream-sse",
                            voice_id=voice_id,
                            fmt="pcm",
                            sr=target_sr,
                            chars=len(text),
                            chunks=chunks,
                            audio_dur_s=audio_dur_s,
                            g2p_ms=g2p_ms,
                            infer_ms=infer_ms,
                            transcode_ms=0.0,
                            ttfa_ms=ttfa_ms,
                            total_ms=total_ms,
                        )
                        done_payload = {
                            "type": "speech.audio.done",
                            "usage": {
                                "input_tokens": input_tokens,
                                "output_tokens": output_tokens,
                                "total_tokens": input_tokens + output_tokens,
                            },
                            "timing": {
                                "g2p_ms": round(g2p_ms, 1),
                                "ttfa_ms": round(ttfa_ms, 1),
                                "total_ms": round(total_ms, 1),
                                "audio_duration_ms": round(audio_dur_s * 1000.0, 1),
                                "rtf": round(rtf, 4),
                                "chunks": chunks,
                            },
                        }
                        yield f"event: speech.audio.done\ndata: {json.dumps(done_payload)}\n\n"
                    finally:
                        await resp.aclose()
                        await client.aclose()

                return StreamingResponse(
                    sse_generator(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                        "X-TTS-Mode": "streaming",
                        "X-TTS-G2P-Ms": f"{g2p_ms:.1f}",
                        "X-Audio-Sample-Rate": str(target_sr),
                        "X-Audio-Channels": "1",
                    },
                )

            # 2. True real-time raw audio streaming (PCM hoặc streaming WAV)
            if can_true_stream_audio:
                stream_payload = {
                    **backend_payload,
                    "stream": True,
                    "stream_format": "audio",
                    "response_format": "pcm",
                }
                client = httpx.AsyncClient(timeout=120.0)
                try:
                    req_obj = client.build_request(
                        "POST", "http://127.0.0.1:8080/v1/audio/speech", json=stream_payload
                    )
                    resp = await client.send(req_obj, stream=True)
                except Exception as e:
                    await client.aclose()
                    raise HTTPException(status_code=500, detail=f"Không thể kết nối đến audio.cpp server: {str(e)}")

                if resp.status_code != 200:
                    err_text = (await resp.aread()).decode("utf-8", errors="replace")
                    await resp.aclose()
                    await client.aclose()
                    raise HTTPException(status_code=resp.status_code, detail=err_text)

                out_sr = target_sr if fmt == "pcm" else BACKEND_PCM_SR
                out_ch = 1 if fmt == "pcm" else BACKEND_PCM_CHANNELS
                out_mime = "audio/pcm" if fmt == "pcm" else "audio/wav"

                async def audio_stream_generator():
                    converter = StreamPcmConverter(target_sr=target_sr, target_channels=1) if fmt == "pcm" else None
                    total_in_bytes = 0
                    chunks = 0
                    t_first_audio: Optional[float] = None
                    try:
                        async for raw_chunk in resp.aiter_raw():
                            if not raw_chunk:
                                continue
                            total_in_bytes += len(raw_chunk)
                            if fmt == "pcm" and converter is not None:
                                out_chunk = converter.process(raw_chunk)
                                if not out_chunk:
                                    continue
                                if t_first_audio is None:
                                    t_first_audio = time.perf_counter()
                                chunks += 1
                                yield out_chunk
                            else:
                                if t_first_audio is None:
                                    t_first_audio = time.perf_counter()
                                    chunks += 1
                                    yield make_streaming_wav_header(BACKEND_PCM_SR, BACKEND_PCM_CHANNELS, 16) + raw_chunk
                                else:
                                    chunks += 1
                                    yield raw_chunk
                    finally:
                        total_ms = (time.perf_counter() - t_start) * 1000.0
                        ttfa_ms = ((t_first_audio - t_start) * 1000.0) if t_first_audio is not None else total_ms
                        audio_dur_s = total_in_bytes / float(BACKEND_PCM_BYTES_PER_SEC)
                        infer_ms = max(0.0, total_ms - g2p_ms)
                        log_tts_metrics(
                            mode=f"stream-{fmt}",
                            voice_id=voice_id,
                            fmt=fmt,
                            sr=out_sr,
                            chars=len(text),
                            chunks=chunks,
                            audio_dur_s=audio_dur_s,
                            g2p_ms=g2p_ms,
                            infer_ms=infer_ms,
                            transcode_ms=0.0,
                            ttfa_ms=ttfa_ms,
                            total_ms=total_ms,
                        )
                        await resp.aclose()
                        await client.aclose()

                return StreamingResponse(
                    audio_stream_generator(),
                    media_type=out_mime,
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                        "X-TTS-Mode": "streaming",
                        "X-TTS-G2P-Ms": f"{g2p_ms:.1f}",
                        "X-Audio-Sample-Rate": str(out_sr),
                        "X-Audio-Channels": str(out_ch),
                    },
                )

            # 3. Chế độ buffered (WAV / MP3 / Opus / AAC / FLAC / non-streaming PCM)
            t_infer_start = time.perf_counter()
            async with httpx.AsyncClient(timeout=120.0) as client:
                try:
                    resp = await client.post("http://127.0.0.1:8080/v1/audio/speech", json=backend_payload)
                except Exception as e:
                    raise HTTPException(status_code=500, detail=f"Không thể kết nối đến audio.cpp server: {str(e)}")

                if resp.status_code != 200:
                    raise HTTPException(status_code=resp.status_code, detail=resp.text)

                audio_bytes = resp.content
            infer_ms = (time.perf_counter() - t_infer_start) * 1000.0

            audio_dur_s = get_wav_duration_seconds(audio_bytes)
            if audio_dur_s <= 0.0:
                try:
                    audio_dur_s = float(resp.headers.get("X-AudioCPP-Audio-Duration-Ms", 0)) / 1000.0
                except Exception:
                    audio_dur_s = 0.0

            transcode_ms = 0.0
            if fmt == "pcm":
                t_tc = time.perf_counter()
                out_bytes, mime = transcode_audio(audio_bytes, fmt="pcm", sample_rate=target_sr, channels=1)
                transcode_ms = (time.perf_counter() - t_tc) * 1000.0
                out_sr = target_sr
            elif fmt != "wav":
                t_tc = time.perf_counter()
                out_bytes, mime = transcode_audio(audio_bytes, fmt=fmt, sample_rate=target_sr)
                transcode_ms = (time.perf_counter() - t_tc) * 1000.0
                out_sr = target_sr
            else:
                out_bytes = audio_bytes
                mime = "audio/wav"
                out_sr = BACKEND_PCM_SR

            total_ms = (time.perf_counter() - t_start) * 1000.0
            ttfa_ms = total_ms
            rtf, rtf_infer = log_tts_metrics(
                mode="buffered",
                voice_id=voice_id,
                fmt=fmt,
                sr=out_sr,
                chars=len(text),
                chunks=1,
                audio_dur_s=audio_dur_s,
                g2p_ms=g2p_ms,
                infer_ms=infer_ms,
                transcode_ms=transcode_ms,
                ttfa_ms=ttfa_ms,
                total_ms=total_ms,
            )

            return Response(
                content=out_bytes,
                media_type=mime,
                headers={
                    "X-TTS-Mode": "buffered",
                    "X-TTS-G2P-Ms": f"{g2p_ms:.1f}",
                    "X-TTS-Infer-Ms": f"{infer_ms:.1f}",
                    "X-TTS-Transcode-Ms": f"{transcode_ms:.1f}",
                    "X-TTS-TTFA-Ms": f"{ttfa_ms:.1f}",
                    "X-TTS-Total-Ms": f"{total_ms:.1f}",
                    "X-TTS-Audio-Duration-Ms": f"{audio_dur_s * 1000.0:.1f}",
                    "X-TTS-RTF": f"{rtf:.4f}",
                    "X-TTS-RTF-Infer": f"{rtf_infer:.4f}",
                },
            )

        web.include_router(v1_router)
        return web