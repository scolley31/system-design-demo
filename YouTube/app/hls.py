"""HLS 相關的純函式（workflow / activity / 測試共用；不碰 I/O）。

名詞（PDF HLD）：
- primary manifest（master.m3u8）：列出每種畫質（BANDWIDTH / RESOLUTION / CODECS）與音軌
- media manifest（{rendition}/index.m3u8）：列出這個畫質的每個 segment（EXTINF 長度 + URL）
- segment：fMP4（init.mp4 + seg_xxxxx.m4s），每段 SEGMENT_SECONDS 秒、從 keyframe 開始、可獨立解碼
"""
import math
import re

from .config import AUDIO_BITRATE_K, LADDER

LEVEL_HEX = {"3.0": "1e", "3.1": "1f", "4.0": "28", "4.1": "29"}


def choose_ladder(src_height: int, ladder=LADDER) -> list[dict]:
    """只產生 ≤ 原片高度的畫質；原片比最低畫質還小 → 至少給一個最低畫質（不放大太多）。"""
    out = [{"name": n, "height": h, "kbps": k, "level": lv} for n, h, k, lv in ladder if h <= max(src_height, 1)]
    if not out:
        n, h, k, lv = ladder[0]
        out = [{"name": n, "height": h, "kbps": k, "level": lv}]
    return out


def plan_segments(duration: float, seg_s: int) -> list[tuple[float, float]]:
    """把影片切成 [start, length) 的時間區間，每個區間是一個平行轉碼任務。最後一段太短（< 1s）就併到前一段。"""
    if duration <= 0:
        return []
    n = max(1, math.ceil(duration / seg_s - 1e-6))
    segs = [(i * seg_s, min(seg_s, duration - i * seg_s)) for i in range(n)]
    if len(segs) > 1 and segs[-1][1] < 1.0:
        s, d = segs[-2]
        segs[-2:] = [(s, d + segs[-1][1])]
    return [(round(s, 3), round(d, 3)) for s, d in segs]


def even_width(height: int, src_w: int, src_h: int) -> int:
    w = round(src_w * height / src_h) if src_h else round(height * 16 / 9)
    return w + (w % 2)


def avc_codec(level: str, profile: str = "main") -> str:
    prof = {"baseline": "42e0", "main": "4d40", "high": "6400"}[profile]
    return f"avc1.{prof}{LEVEL_HEX[level]}"


def parse_media_playlist(text: str) -> list[tuple[float, str]]:
    """[(duration, uri)]"""
    out, dur = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line and not line.startswith("#") and dur is not None:
            out.append((dur, line))
            dur = None
    return out


def bandwidth(segments: list[tuple[float, int]]) -> tuple[int, int]:
    """(peak, average) bits/s；segments = [(duration_s, bytes)]。HLS 規範：BANDWIDTH 用最大的 segment 位元率。"""
    rates = [b * 8 / d for d, b in segments if d > 0]
    total_d = sum(d for d, _ in segments)
    avg = sum(b for _, b in segments) * 8 / total_d if total_d else 0
    return (int(max(rates)) if rates else 0), int(avg)


def master_playlist(renditions: list[dict], audio: dict | None, fps: float) -> str:
    """renditions: [{name, width, height, level, peak_bps, avg_bps}]，由低到高。"""
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
    codecs_audio = ""
    if audio:
        lines.append('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="default",LANGUAGE="und",DEFAULT=YES,'
                     'AUTOSELECT=YES,CHANNELS="2",URI="audio/index.m3u8"')
        codecs_audio = ",mp4a.40.2"
    a_peak = audio.get("peak_bps", AUDIO_BITRATE_K * 1000) if audio else 0
    a_avg = audio.get("avg_bps", AUDIO_BITRATE_K * 1000) if audio else 0
    for r in sorted(renditions, key=lambda x: x["height"]):
        attrs = [f"BANDWIDTH={r['peak_bps'] + a_peak}", f"AVERAGE-BANDWIDTH={r['avg_bps'] + a_avg}",
                 f"RESOLUTION={r['width']}x{r['height']}", f'CODECS="{avc_codec(r["level"])}{codecs_audio}"',
                 f"FRAME-RATE={fps:.3f}"]
        if audio:
            attrs.append('AUDIO="aud"')
        lines += ["#EXT-X-STREAM-INF:" + ",".join(attrs), f"{r['name']}/index.m3u8"]
    return "\n".join(lines) + "\n"


def parse_fps(rate: str | None) -> float:
    """ffprobe 的 r_frame_rate（例如 "30000/1001"）。"""
    if not rate or not re.match(r"^\d+(/\d+)?$", rate):
        return 30.0
    a, _, b = rate.partition("/")
    f = int(a) / int(b or 1) if int(b or 1) else 30.0
    return f if 1 <= f <= 120 else 30.0


def output_fps(src_fps: float) -> float:
    """輸出固定幀率（≤ 30）：每個分段獨立編碼時幀率一致，concat 起來才不會卡頓。"""
    return src_fps if src_fps <= 30.5 else src_fps / 2
