"""純函式：畫質梯、分段、manifest、part 規劃、事件解析。"""
import math

import pytest

from app import hls
from app.blob import MAX_PARTS, MIN_PART, plan_parts, raw_key, video_id_from_raw_key
from app.trigger import keys_from_event


def test_ladder_only_up_to_source_height():
    assert [r["name"] for r in hls.choose_ladder(1080)] == ["240p", "360p", "480p", "720p", "1080p"]
    assert [r["name"] for r in hls.choose_ladder(720)] == ["240p", "360p", "480p", "720p"]
    assert [r["name"] for r in hls.choose_ladder(500)] == ["240p", "360p", "480p"]
    assert [r["name"] for r in hls.choose_ladder(144)] == ["240p"]          # 比最低畫質還小：至少一個


def test_plan_segments_cover_whole_duration():
    for dur in (0.5, 3.9, 4.0, 4.2, 10.0, 61.3, 600.0):
        segs = hls.plan_segments(dur, 4)
        assert segs[0][0] == 0
        assert math.isclose(sum(d for _, d in segs), dur, abs_tol=1e-2)
        for (s1, d1), (s2, _) in zip(segs, segs[1:]):
            assert math.isclose(s1 + d1, s2, abs_tol=1e-3)                   # 連續、不重疊
        assert all(d >= 1.0 or len(segs) == 1 for _, d in segs)             # 太短的尾巴併進前一段


def test_plan_segments_tail_merge():
    assert hls.plan_segments(8.4, 4) == [(0, 4), (4, 4.4)]
    assert hls.plan_segments(9.5, 4) == [(0, 4), (4, 4), (8, 1.5)]


def test_master_playlist():
    rs = [{"name": "720p", "width": 1280, "height": 720, "level": "3.1", "peak_bps": 3_000_000, "avg_bps": 2_500_000},
          {"name": "240p", "width": 426, "height": 240, "level": "3.0", "peak_bps": 450_000, "avg_bps": 380_000}]
    m = hls.master_playlist(rs, {"peak_bps": 130_000, "avg_bps": 128_000}, 30.0)
    lines = m.strip().splitlines()
    assert lines[0] == "#EXTM3U"
    assert any(line.startswith("#EXT-X-MEDIA:TYPE=AUDIO") and 'URI="audio/index.m3u8"' in line for line in lines)
    inf = [line for line in lines if line.startswith("#EXT-X-STREAM-INF")]
    assert "RESOLUTION=426x240" in inf[0] and "RESOLUTION=1280x720" in inf[1]     # 低 → 高
    assert "BANDWIDTH=580000" in inf[0]                                            # 視訊 peak + 音訊 peak
    assert 'CODECS="avc1.4d401f,mp4a.40.2"' in inf[1] and 'AUDIO="aud"' in inf[1]
    assert lines[lines.index(inf[1]) + 1] == "720p/index.m3u8"
    no_audio = hls.master_playlist(rs[:1], None, 25)
    assert "EXT-X-MEDIA" not in no_audio and 'CODECS="avc1.4d401f"' in no_audio


def test_parse_media_playlist_and_bandwidth():
    pl = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF:4.000000,\nseg_00000.m4s\n" \
         "#EXTINF:2.500000,\nseg_00001.m4s\n#EXT-X-ENDLIST\n"
    segs = hls.parse_media_playlist(pl)
    assert segs == [(4.0, "seg_00000.m4s"), (2.5, "seg_00001.m4s")]
    peak, avg = hls.bandwidth([(4.0, 500_000), (2.5, 500_000)])
    assert peak == 1_600_000 and avg == int(1_000_000 * 8 / 6.5)


def test_fps_and_width():
    assert hls.parse_fps("30000/1001") == pytest.approx(29.97, 0.01)
    assert hls.parse_fps("0/0") == 30.0 and hls.parse_fps(None) == 30.0
    assert hls.output_fps(60) == 30 and hls.output_fps(24) == 24
    assert hls.even_width(240, 1920, 1080) == 428 and hls.even_width(720, 1920, 1080) == 1280
    assert hls.even_width(360, 1080, 1920) % 2 == 0                     # 直式影片


def test_plan_parts():
    assert plan_parts(1) == (8 * 1024 * 1024, 1)
    assert plan_parts(100 * 1024 * 1024) == (8 * 1024 * 1024, 13)
    part, n = plan_parts(200 * 1024 ** 3 // 4)                          # 50GB：8MB 會超過 10,000 個 part → 放大
    assert n <= MAX_PARTS and part >= MIN_PART and part * n >= 200 * 1024 ** 3 // 4
    with pytest.raises(ValueError):
        plan_parts(0)
    with pytest.raises(ValueError):
        plan_parts(51 * 1024 ** 3)


def test_raw_key_roundtrip_and_events():
    assert video_id_from_raw_key(raw_key("v_0123456789ab")) == "v_0123456789ab"
    assert video_id_from_raw_key("raw/x/other") is None
    minio = {"Records": [{"s3": {"bucket": {"name": "tube-raw"}, "object": {"key": "raw%2Fv_0123456789ab%2Fsource"}}}]}
    assert keys_from_event(minio) == [("tube-raw", "raw/v_0123456789ab/source")]
    eb = {"source": "aws.s3", "detail": {"bucket": {"name": "tube-raw"}, "object": {"key": "raw/v_1/source"}}}
    assert keys_from_event(eb) == [("tube-raw", "raw/v_1/source")]
