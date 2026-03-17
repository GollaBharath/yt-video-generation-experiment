"""Assembly module — composites clips + audio onto background -> 1080x1920 final video + SRT."""
import json
import subprocess
import tempfile
import wave
from pathlib import Path


TECHNICAL_SCENE_TYPES = {"terminal", "diagram", "browser"}
X_OFFSET = 90   # (1080 - 900) / 2
Y_OFFSET = 360  # (1920 - 1200) / 2


def _probe_duration_ms(video_path: str) -> float:
    """Return video duration in milliseconds via ffprobe."""
    result = subprocess.run([
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path,
    ], capture_output=True, text=True, check=True)
    return float(result.stdout.strip()) * 1000


def _wav_duration_ms(wav_path: str) -> int:
    with wave.open(wav_path, "rb") as wf:
        return int(wf.getnframes() / wf.getframerate() * 1000)


def _duration_match(clip_path: str, audio_dur_ms: float, tmpdir: Path, label: str) -> str:
    """Adjust clip duration to match audio_dur_ms. Returns path to adjusted clip."""
    clip_dur_ms = _probe_duration_ms(clip_path)
    out_path = tmpdir / f"{label}_matched.mp4"

    if abs(clip_dur_ms - audio_dur_ms) < 50:
        # Close enough — no adjustment needed
        return clip_path

    if clip_dur_ms < audio_dur_ms:
        # Freeze last frame to extend
        extra_s = (audio_dur_ms - clip_dur_ms) / 1000.0
        subprocess.run([
            "ffmpeg", "-y", "-i", clip_path,
            "-vf", f"tpad=stop_mode=clone:stop_duration={extra_s}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
            str(out_path),
        ], check=True)
    else:
        # Speed up clip to match audio duration
        ratio = audio_dur_ms / clip_dur_ms
        if ratio < (1 / 1.5):
            print(f"WARNING: speedup ratio {ratio:.2f} > 1.5x for {label} — too many commands for its narration")
        setpts = f"PTS*{ratio}"
        subprocess.run([
            "ffmpeg", "-y", "-i", clip_path,
            "-vf", f"setpts={setpts}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
            str(out_path),
        ], check=True)

    return str(out_path)


def assemble(scene_graph_path: str, build_dir: str, background_path: str) -> str:
    """Assemble all clips and audio into a final 1080x1920 video.

    Returns path to build/output/final.mp4.
    """
    build = Path(build_dir)
    output_dir = build / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    with open(scene_graph_path) as f:
        graph = json.load(f)

    scenes = graph["scenes"]

    # Gather effective durations, duration-matched clips, and audio paths
    effective_durations: list[float] = []
    matched_clips: list[str] = []

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        for i, scene in enumerate(scenes):
            scene_type = scene["type"]
            clip_name_map = {
                "terminal": f"{i:02d}_terminal.mp4",
                "browser": f"{i:02d}_browser.mp4",
                "diagram": f"{i:02d}_diagram.mp4",
                "text_overlay": f"{i:02d}_text_overlay.mp4",
            }
            clip_path = build / "clips" / clip_name_map[scene_type]
            wav_path = build / "audio" / f"{i:02d}.wav"

            if wav_path.exists():
                audio_dur = _wav_duration_ms(str(wav_path))
            else:
                audio_dur = scene["duration_ms"]

            matched = _duration_match(str(clip_path), audio_dur, tmp, f"{i:02d}_{scene_type}")
            matched_clips.append(matched)
            effective_durations.append(audio_dur / 1000.0)

        total_duration = sum(effective_durations)

        # Build ffmpeg filtergraph for compositing
        # Inputs: background + all matched clips
        inputs = ["-stream_loop", "-1", "-i", background_path]
        for clip in matched_clips:
            inputs += ["-i", clip]

        n = len(scenes)
        # Build filter_complex:
        # 1. Scale background and loop to cover total duration
        # 2. For each scene, overlay clip onto background at the correct time offset
        filter_lines = []

        # Scale background
        filter_lines.append(f"[0:v]scale=1080:1920,fps=30,trim=duration={total_duration}[bg]")

        # Each clip gets trimmed to its effective duration, then overlaid
        # We'll concatenate the overlay stages
        current_offset = 0.0
        prev_label = "bg"
        for i, (clip, dur) in enumerate(zip(matched_clips, effective_durations)):
            clip_label = f"c{i}"
            out_label = f"v{i}"

            # Trim the clip to its effective duration and set timestamps
            filter_lines.append(
                f"[{i+1}:v]setpts=PTS-STARTPTS[{clip_label}]"
            )

            # Overlay with enable time window
            filter_lines.append(
                f"[{prev_label}][{clip_label}]overlay="
                f"x={X_OFFSET}:y={Y_OFFSET}:"
                f"enable='between(t,{current_offset:.3f},{current_offset + dur:.3f})'"
                f"[{out_label}]"
            )

            prev_label = out_label
            current_offset += dur

        filter_complex = ";".join(filter_lines)

        # Build audio concat: silence for scenes without audio, wav for those with
        audio_inputs = []
        audio_filter_parts = []
        ai = n + 1  # input index offset (input 0 = bg, 1..n = clips)

        for i, scene in enumerate(scenes):
            wav_path = build / "audio" / f"{i:02d}.wav"
            dur = effective_durations[i]
            if wav_path.exists():
                inputs += ["-i", str(wav_path)]
                audio_filter_parts.append(f"[{ai}:a]")
                ai += 1
            else:
                # Silent segment of correct duration
                audio_filter_parts.append(
                    f"aevalsrc=0:d={dur:.3f}[sil{i}];[sil{i}]"
                )
                # Rewrite to avoid malformed filter — use anullsrc instead
                # We'll handle this by prepending anullsrc as a complex filter
                pass

        # Simpler audio approach: concat all available WAVs with silence gaps
        audio_concat_filter = _build_audio_filter(
            scenes, effective_durations, build, inputs, ai
        )

        # Final output
        final_path = output_dir / "final.mp4"

        full_filter = filter_complex
        if audio_concat_filter["filter"]:
            full_filter += ";" + audio_concat_filter["filter"]
            inputs += audio_concat_filter["extra_inputs"]

        cmd = (
            ["ffmpeg", "-y"]
            + inputs
            + [
                "-filter_complex", full_filter,
                "-map", f"[{prev_label}]",
                "-map", audio_concat_filter["out_label"],
                "-c:v", "libx264",
                "-c:a", "aac",
                "-pix_fmt", "yuv420p",
                "-r", "30",
                "-shortest",
                str(final_path),
            ]
        )
        subprocess.run(cmd, check=True)

        # Generate SRT captions
        _generate_srt(scenes, effective_durations, build, output_dir / "captions.srt")

    return str(final_path.resolve())


def _build_audio_filter(
    scenes: list,
    effective_durations: list[float],
    build: Path,
    inputs_list: list,
    next_input_idx: int,
) -> dict:
    """Build an ffmpeg audio filter that concatenates all scene audio (with silence for gaps)."""
    parts = []
    extra_inputs = []
    idx = next_input_idx

    for i, (scene, dur) in enumerate(zip(scenes, effective_durations)):
        wav_path = build / "audio" / f"{i:02d}.wav"
        if wav_path.exists():
            extra_inputs += ["-i", str(wav_path)]
            parts.append(f"[{idx}:a]apad=pad_dur={dur:.3f}[a{i}]")
            idx += 1
        else:
            parts.append(f"anullsrc=r=22050:cl=mono:d={dur:.3f}[a{i}]")

    concat_inputs = "".join(f"[a{i}]" for i in range(len(scenes)))
    parts.append(f"{concat_inputs}concat=n={len(scenes)}:v=0:a=1[aout]")

    return {
        "filter": ";".join(parts),
        "out_label": "[aout]",
        "extra_inputs": extra_inputs,
    }


def _generate_srt(
    scenes: list,
    effective_durations: list[float],
    build: Path,
    srt_path: Path,
) -> None:
    """Generate SRT captions for technical scenes (terminal, diagram, browser)."""
    entries = []
    offset = 0.0
    counter = 1

    for i, (scene, dur) in enumerate(zip(scenes, effective_durations)):
        scene_type = scene["type"]
        if scene_type not in TECHNICAL_SCENE_TYPES:
            offset += dur
            continue

        timing_path = build / "audio" / f"{i:02d}.json"
        if not timing_path.exists():
            offset += dur
            continue

        with open(timing_path) as f:
            data = json.load(f)

        words = data.get("words", [])
        # Group into caption lines of ~7 words
        group_size = 7
        for g in range(0, len(words), group_size):
            chunk = words[g: g + group_size]
            if not chunk:
                continue
            start_abs = offset + chunk[0]["start"]
            end_abs = offset + chunk[-1]["end"]
            text = " ".join(w["word"] for w in chunk)
            entries.append((counter, start_abs, end_abs, text))
            counter += 1

        offset += dur

    def _ts(s: float) -> str:
        h = int(s // 3600)
        m = int((s % 3600) // 60)
        sec = s % 60
        return f"{h:02d}:{m:02d}:{sec:06.3f}".replace(".", ",")

    lines = []
    for num, start, end, text in entries:
        lines += [str(num), f"{_ts(start)} --> {_ts(end)}", text, ""]

    srt_path.write_text("\n".join(lines))
