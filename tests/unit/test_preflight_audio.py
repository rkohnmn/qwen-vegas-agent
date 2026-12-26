from __future__ import annotations

import json
import subprocess
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from orchestrator import cli
from orchestrator.contracts import check_run_manifest, validate
from perception import audio, preflight


def completed(stdout: str, *, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["fake"], returncode=returncode, stdout=stdout, stderr=""
    )


def test_preflight_uses_argument_lists_and_reports_media_risks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "clip with spaces $(literal).mkv"
    media.write_bytes(b"read-only sentinel")
    calls: list[tuple[list[str], dict[str, Any]]] = []
    metadata = {
        "format": {"format_name": "matroska,webm", "duration": "4.000"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 1920,
                "height": 1080,
                "avg_frame_rate": "30000/1001",
                "r_frame_rate": "30/1",
                "duration": "4.000",
            },
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": "32000",
                "channels": 2,
            },
            {
                "index": 2,
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": "48000",
                "channels": 2,
            },
        ],
    }
    frames = {
        "frames": [
            {"best_effort_timestamp_time": str(stamp)}
            for stamp in ("0", "0.033", "0.067", "0.133", "0.167")
        ]
    }
    responses = iter((metadata, frames))

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return completed(json.dumps(next(responses)))

    monkeypatch.setattr(preflight.shutil, "which", lambda _: "ffprobe.exe")
    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    result = preflight.probe_media(media, sample_packet_count=64)

    assert result.duration == Fraction(4)
    assert result.frame_rate == Fraction(30000, 1001)
    assert result.real_frame_rate == Fraction(30, 1)
    assert result.vfr_detected is True
    assert len(result.audio_streams) == 2
    assert result.video_streams[0].codec == "hevc"
    assert {warning.code for warning in result.warnings} == {
        preflight.WarningCode.VFR,
        preflight.WarningCode.UNSUPPORTED_CONTAINER_RISK,
        preflight.WarningCode.HEVC_RISK,
        preflight.WarningCode.MULTI_AUDIO,
        preflight.WarningCode.ODD_SAMPLE_RATE,
    }
    assert all(kwargs["shell"] is False for _, kwargs in calls)
    assert all(args[-1] == str(media) for args, _ in calls)
    assert any("$(literal)" in args[-1] for args, _ in calls)
    assert any("%+#80" in args for args, _ in calls)
    assert media.read_bytes() == b"read-only sentinel"


def test_preflight_looks_ahead_before_classifying_bounded_timestamp_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fixture")
    metadata = {
        "format": {"format_name": "mov,mp4", "duration": "2"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "avg_frame_rate": "2997/100",
                "r_frame_rate": "2997/100",
                "duration": "2",
            }
        ],
    }
    responses: list[dict[str, Any]] = []
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return completed(json.dumps(responses.pop(0)))

    monkeypatch.setattr(preflight.shutil, "which", lambda _: "ffprobe.exe")
    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    # The extra frame is outside the requested window and mimics an incomplete
    # decoder tail after ffprobe stops at a packet-count boundary.
    responses.extend(
        [
            metadata,
            {
                "frames": [
                    {"best_effort_timestamp_time": stamp}
                    for stamp in (
                        "0",
                        "0.033367",
                        "0.066733",
                        "0.100100",
                        "0.133467",
                        "0.166833",
                        "0.266933",
                    )
                ]
            },
        ]
    )
    constant = preflight.probe_media(media, sample_packet_count=5)

    assert constant.vfr_detected is False
    assert len(constant.sampled_frame_timestamps) == 5
    assert "%+#21" in calls[1]

    # A cadence change inside the requested window must still be detected.
    responses.extend(
        [
            metadata,
            {
                "frames": [
                    {"best_effort_timestamp_time": stamp}
                    for stamp in (
                        "0",
                        "0.033367",
                        "0.066733",
                        "0.133466",
                        "0.166833",
                        "0.200200",
                        "0.233567",
                    )
                ]
            },
        ]
    )
    variable = preflight.probe_media(media, sample_packet_count=5)

    assert variable.vfr_detected is True
    assert len(variable.sampled_frame_timestamps) == 5
    assert media.read_bytes() == b"fixture"


def test_preflight_identifies_constant_rational_frame_intervals() -> None:
    fps = Fraction(30000, 1001)
    stamps = tuple(Fraction(index, 1) / fps for index in range(5))

    assert preflight._intervals_vary(stamps) is False
    assert preflight._intervals_vary(stamps[:2]) is None


def test_preflight_warns_when_audio_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "silent.mp4"
    media.write_bytes(b"fixture")
    metadata = {
        "format": {"format_name": "mov,mp4", "duration": "2"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "avg_frame_rate": "24/1",
                "r_frame_rate": "24/1",
                "duration": "2",
            }
        ],
    }
    frames = {"frames": [{"best_effort_timestamp_time": str(i / 24)} for i in range(5)]}
    responses = iter((metadata, frames))
    monkeypatch.setattr(preflight.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda *_args, **_kwargs: completed(json.dumps(next(responses))),
    )

    result = preflight.probe_media(media)

    assert result.vfr_detected is False
    assert preflight.WarningCode.NO_AUDIO in {warning.code for warning in result.warnings}


def test_preflight_missing_binary_fails_with_safe_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fixture")
    monkeypatch.setattr(preflight.shutil, "which", lambda _: None)

    with pytest.raises(preflight.MediaToolError, match="not installed"):
        preflight.probe_media(media)


def test_extract_audio_uses_stream_specific_cache_and_never_shells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source $(literal).mp4"
    source.write_bytes(b"read-only source")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        target = Path(args[-1])
        with wave.open(str(target), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 160)
        return completed("")

    monkeypatch.setattr(audio.shutil, "which", lambda _: "ffmpeg.exe")
    monkeypatch.setattr(audio.subprocess, "run", fake_run)

    first = audio.extract_audio_stream(source, 3, tmp_path / "cache")
    second = audio.extract_audio_stream(source, 3, tmp_path / "cache")

    assert first.path == second.path
    assert first.cache_key == second.cache_key
    assert first.sample_count == 160
    samples, sample_rate = audio.read_pcm16_mono(first.path)
    assert len(samples) == 160
    assert sample_rate == 16000
    assert len(calls) == 1
    assert calls[0][0][calls[0][0].index("-map") + 1] == "0:3"
    assert calls[0][0][calls[0][0].index("-ar") + 1] == "16000"
    assert calls[0][1]["shell"] is False
    assert str(source) in calls[0][0]
    assert source.read_bytes() == b"read-only source"


def test_extract_audio_fails_cleanly_without_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"read-only source")
    monkeypatch.setattr(audio.shutil, "which", lambda _: None)

    with pytest.raises(audio.AudioExtractionError, match="ffmpeg is not installed"):
        audio.extract_audio_stream(source, 0, tmp_path / "cache")

    assert source.read_bytes() == b"read-only source"


def test_preflight_block_writes_current_run_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "synthetic-input.mp4"
    source.write_bytes(b"read-only source sentinel")
    run_root = tmp_path / "runs"
    cache_root = tmp_path / "cache"
    monkeypatch.setattr(cli, "_load_settings", lambda: {"paths": {"cache": str(cache_root)}})

    def fail_preflight(_source: Path) -> None:
        raise preflight.MediaToolError("ffprobe is not installed or not available on PATH")

    monkeypatch.setattr(cli, "probe_media", fail_preflight)
    with pytest.raises(cli.DryRunError, match="ffprobe"):
        cli.run_dry_run(
            source,
            max_seconds=120,
            planner_name="baseline",
            output_root=run_root,
            cache_root=cache_root,
        )

    manifest_paths = list(run_root.glob("*/run_manifest.json"))
    assert len(manifest_paths) == 1
    manifest = json.loads(manifest_paths[0].read_text(encoding="utf-8"))
    assert validate("run_manifest", manifest) == []
    assert check_run_manifest(manifest) == []
    assert manifest["schemas"]["ops"] == "1.1.0"
    assert manifest["outcome"]["status"] == "blocked"
    assert manifest["outcome"]["code"] == "E_MEDIA_TOOL"
    assert manifest["stages"][0]["name"] == "preflight"
    assert manifest["stages"][0]["wall_clock_ms"] >= 0
    assert manifest["source_integrity"]["unchanged"] is True
    assert (
        manifest["source_integrity"]["sha256_before"]
        == manifest["source_integrity"]["sha256_after"]
    )
    assert {item.name for item in manifest_paths[0].parent.iterdir()} == {"run_manifest.json"}
    assert source.read_bytes() == b"read-only source sentinel"


def test_dry_run_and_transcribe_reject_video_without_audio_as_typed_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.stages import run_transcribe

    source = tmp_path / "silent.mp4"
    source.write_bytes(b"read-only source sentinel")
    run_root = tmp_path / "runs"
    cache_root = tmp_path / "cache"
    monkeypatch.setattr(cli, "_load_settings", lambda: {"paths": {"cache": str(cache_root)}})
    probe = preflight.MediaProbe(
        container_names=("mov,mp4",),
        duration=Fraction(2),
        streams=(
            preflight.StreamInfo(
                index=0,
                kind="video",
                codec="h264",
                profile=None,
                duration=Fraction(2),
                frame_rate=Fraction(24),
                real_frame_rate=Fraction(24),
                sample_rate=None,
                channels=None,
                channel_layout=None,
                width=320,
                height=240,
            ),
        ),
        frame_rate=Fraction(24),
        real_frame_rate=Fraction(24),
        vfr_detected=False,
        sampled_frame_timestamps=(Fraction(0), Fraction(1, 24), Fraction(1, 12)),
        warnings=(preflight.MediaWarning(preflight.WarningCode.NO_AUDIO, "no audio stream"),),
    )
    monkeypatch.setattr(cli, "probe_media", lambda _source: probe)
    monkeypatch.setattr("orchestrator.stages.probe_media", lambda _source: probe)
    monkeypatch.setattr("orchestrator.stages.hash_media_file", lambda _source: "sha256:" + "a" * 64)
    monkeypatch.setattr(cli, "hash_media_file", lambda _source: "sha256:" + "a" * 64)

    with pytest.raises(cli.DryRunError, match="no audio stream"):
        cli.run_dry_run(
            source,
            max_seconds=120,
            planner_name="baseline",
            output_root=run_root,
            cache_root=cache_root,
        )
    with pytest.raises(cli.DryRunError, match="no audio stream"):
        run_transcribe(source, max_seconds=120, output_root=run_root / "transcribe")
    assert source.read_bytes() == b"read-only source sentinel"
