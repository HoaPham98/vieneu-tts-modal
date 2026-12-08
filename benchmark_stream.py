#!/usr/bin/env python3
"""Kiểm tra real streaming vs buffered streaming, đo TTFA và RTF cho VieNeu-TTS API."""

import argparse
import base64
import http.client
import io
import json
import statistics
import time
import urllib.parse
import wave
from pathlib import Path
from typing import Optional

DEFAULT_TEXT = (
    "Xin chào, đây là bài kiểm tra phát âm trực tuyến theo thời gian thực của hệ thống VieNeu TTS. "
    "Nếu hệ thống thực sự stream từng khung âm thanh tám mươi mili giây, "
    "bạn sẽ thấy gói âm thanh đầu tiên tới rất sớm và các gói tiếp theo trải đều theo thời gian."
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Kiểm tra streaming thật/giả, TTFA và RTF cho endpoint /v1/audio/speech."
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8000",
        help="Base URL của server (mặc định: http://127.0.0.1:8000)",
    )
    parser.add_argument("--api-key", default="", help="Bearer API key (nếu server bật auth)")
    parser.add_argument("--voice", default="ngoc_huyen", help="Voice ID (mặc định: ngoc_huyen)")
    parser.add_argument(
        "--mode",
        choices=["sse", "pcm", "wav", "buffered", "all"],
        default="sse",
        help="Chế độ cần kiểm tra (mặc định: sse)",
    )
    parser.add_argument("--sample-rate", type=int, default=24000, help="Sample rate cho sse/pcm (mặc định: 24000)")
    parser.add_argument("--text", default=DEFAULT_TEXT, help="Văn bản tiếng Việt để tổng hợp")
    parser.add_argument("--save", default="", help="Đường dẫn file .wav để lưu audio nhận được (tùy chọn)")
    parser.add_argument("--timeout", type=float, default=120.0, help="HTTP timeout tính bằng giây")
    return parser.parse_args()


def open_connection(base_url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parsed = urllib.parse.urlparse(base_url.rstrip("/"))
    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(parsed.netloc, timeout=timeout)
    elif parsed.scheme == "http":
        conn = http.client.HTTPConnection(parsed.netloc, timeout=timeout)
    else:
        raise ValueError(f"URL không hợp lệ (cần http:// hoặc https://): {base_url}")
    base_path = parsed.path.rstrip("/")
    return conn, f"{base_path}/v1/audio/speech"


def save_pcm_to_wav(path: Path, pcm_bytes: bytes, sample_rate: int, channels: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm_bytes)


def classify_streaming(chunks: int, spread_ms: float, ttfa_ms: float, total_ms: float) -> str:
    if chunks >= 3 and spread_ms >= 200.0 and total_ms > 0 and ttfa_ms < total_ms * 0.75:
        return "REAL STREAMING"
    if total_ms > 0 and (ttfa_ms >= total_ms * 0.85 or spread_ms < 100.0):
        return "BUFFERED / FAKE STREAMING"
    return "INCONCLUSIVE (audio too short — try longer --text)"


def run_single(
    mode: str,
    base_url: str,
    api_key: str,
    voice: str,
    sample_rate: int,
    text: str,
    save_path: Optional[Path],
    timeout: float,
) -> bool:
    payload: dict = {
        "model": "vieneu-v3-turbo",
        "voice": voice,
        "input": text,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    if mode == "sse":
        payload["stream"] = True
        payload["stream_format"] = "sse"
        payload["response_format"] = "pcm"
        payload["sample_rate"] = sample_rate
        headers["Accept"] = "text/event-stream"
    elif mode == "pcm":
        payload["stream"] = True
        payload["stream_format"] = "audio"
        payload["response_format"] = "pcm"
        payload["sample_rate"] = sample_rate
    elif mode == "wav":
        payload["stream"] = True
        payload["stream_format"] = "audio"
        payload["response_format"] = "wav"
    else:
        payload["stream"] = False
        payload["response_format"] = "wav"

    conn, endpoint_path = open_connection(base_url, timeout)
    body_bytes = json.dumps(payload).encode("utf-8")

    t_start = time.perf_counter()
    try:
        conn.request("POST", endpoint_path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        print(f"\n=== Mode: {mode} | HTTP {resp.status} ===")
        for hk in sorted(resp_headers):
            if hk.startswith("x-tts-") or hk.startswith("x-audio") or hk in ("content-type", "transfer-encoding"):
                print(f"  header {hk}: {resp_headers[hk]}")

        if resp.status != 200:
            err = resp.read().decode("utf-8", errors="replace")
            print(f"  ERROR: {err}")
            return False

        chunk_times: list[float] = []
        raw_audio = bytearray()
        server_timing: Optional[dict] = None

        if mode == "sse":
            while True:
                line_bytes = resp.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                etype = event.get("type")
                if etype == "speech.audio.delta" and event.get("audio"):
                    chunk_times.append(time.perf_counter())
                    raw_audio.extend(base64.b64decode(event["audio"]))
                elif etype == "speech.audio.done":
                    server_timing = event.get("timing")
        else:
            while True:
                chunk = resp.read1(4096)
                if not chunk:
                    break
                chunk_times.append(time.perf_counter())
                raw_audio.extend(chunk)
    finally:
        conn.close()

    t_end = time.perf_counter()
    total_ms = (t_end - t_start) * 1000.0
    chunks = len(chunk_times)
    ttfa_ms = ((chunk_times[0] - t_start) * 1000.0) if chunks > 0 else total_ms
    spread_ms = ((chunk_times[-1] - chunk_times[0]) * 1000.0) if chunks >= 2 else 0.0
    deltas_ms = [(chunk_times[i] - chunk_times[i - 1]) * 1000.0 for i in range(1, chunks)]
    median_delta_ms = statistics.median(deltas_ms) if deltas_ms else 0.0

    audio_dur_s = 0.0
    out_sr = int(resp_headers.get("x-audio-sample-rate", sample_rate if mode in ("sse", "pcm") else 48000))
    out_ch = int(resp_headers.get("x-audio-channels", 1 if mode in ("sse", "pcm") else 2))

    if mode == "buffered":
        try:
            with wave.open(io.BytesIO(raw_audio), "rb") as w:
                sr = w.getframerate()
                out_sr = sr
                out_ch = w.getnchannels()
                audio_dur_s = w.getnframes() / float(sr) if sr > 0 else 0.0
        except Exception:
            audio_dur_s = 0.0
    elif mode == "wav":
        pcm_payload = bytes(raw_audio[44:]) if bytes(raw_audio[:4]) == b"RIFF" and len(raw_audio) > 44 else bytes(raw_audio)
        bytes_per_sec = out_sr * out_ch * 2
        audio_dur_s = len(pcm_payload) / float(bytes_per_sec) if bytes_per_sec > 0 else 0.0
    else:
        bytes_per_sec = out_sr * out_ch * 2
        audio_dur_s = len(raw_audio) / float(bytes_per_sec) if bytes_per_sec > 0 else 0.0

    rtf = (total_ms / 1000.0) / audio_dur_s if audio_dur_s > 0 else 0.0
    ttfa_ratio = (ttfa_ms / total_ms) if total_ms > 0 else 1.0

    print(f"  Client TTFA : {ttfa_ms:.1f} ms")
    if server_timing:
        print(
            f"  Server timing: ttfa={server_timing.get('ttfa_ms')} ms | "
            f"g2p={server_timing.get('g2p_ms')} ms | "
            f"total={server_timing.get('total_ms')} ms | "
            f"rtf={server_timing.get('rtf')}"
        )
    print(f"  Total time  : {total_ms:.1f} ms")
    print(f"  Audio dur   : {audio_dur_s:.3f} s ({out_sr} Hz, {out_ch} ch, {len(raw_audio)} bytes)")
    print(f"  RTF (client): {rtf:.3f}")
    print(
        f"  Chunks      : {chunks} | spread={spread_ms:.1f} ms | "
        f"ttfa/total={ttfa_ratio:.2f} | median_gap={median_delta_ms:.1f} ms"
    )

    if mode in ("sse", "pcm", "wav"):
        verdict = classify_streaming(chunks, spread_ms, ttfa_ms, total_ms)
        print(f"  Verdict     : {verdict}")

    if save_path is not None and len(raw_audio) > 0:
        if mode == "buffered":
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_bytes(bytes(raw_audio))
        elif mode == "wav":
            pcm_payload = bytes(raw_audio[44:]) if bytes(raw_audio[:4]) == b"RIFF" and len(raw_audio) > 44 else bytes(raw_audio)
            save_pcm_to_wav(save_path, pcm_payload, out_sr, out_ch)
        else:
            save_pcm_to_wav(save_path, bytes(raw_audio), out_sr, out_ch)
        print(f"  Saved audio : {save_path}")

    return True


def main() -> int:
    args = parse_args()
    modes = ["sse", "pcm", "wav", "buffered"] if args.mode == "all" else [args.mode]
    all_ok = True
    for m in modes:
        save_path: Optional[Path] = None
        if args.save:
            base_save = Path(args.save)
            save_path = (
                base_save.with_name(f"{base_save.stem}_{m}{base_save.suffix or '.wav'}")
                if len(modes) > 1
                else base_save
            )
        ok = run_single(
            mode=m,
            base_url=args.url,
            api_key=args.api_key,
            voice=args.voice,
            sample_rate=args.sample_rate,
            text=args.text,
            save_path=save_path,
            timeout=args.timeout,
        )
        if not ok:
            all_ok = False
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
