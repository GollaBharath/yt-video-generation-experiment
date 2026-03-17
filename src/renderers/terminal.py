"""Terminal renderer — scene dict -> 900x1200 MP4 via VHS."""
import subprocess
import tempfile
from pathlib import Path

RENDERER_VERSION = "1"


def render(scene: dict, index: int, build_dir: str) -> str:
    """Render a terminal scene using VHS, then crop/scale to 900x1200 with ffmpeg.

    Returns the absolute path to the rendered clip.
    """
    build_path = Path(build_dir)
    clips_dir = build_path / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    content = scene["content"]
    commands = content.get("commands", [])
    prompt = content.get("prompt", "$ ")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        tape_path = tmp / f"{index:02d}.tape"
        raw_mp4 = tmp / f"{index:02d}_raw.mp4"

        tape_lines = [
            "Env PAGER cat",
            "Env GIT_PAGER cat",
            "Env MANPAGER cat",
            "Set Width 75",
            "Set Height 40",
            "Set FontSize 20",
            "Set Margin 0",
            "Set BorderRadius 0",
            "Set Padding 4",
            "Set Theme { Background \"#0d0d0d\", Foreground \"#f8f8f2\", Cursor \"#f8f8f2\" }",
            f"Output {raw_mp4}",
            "",
            "Hide",
            f"Type {repr(prompt)}",
            "Show",
        ]

        for cmd in commands:
            delay = cmd.get("delay_ms", 500)
            tape_lines.append(f"Sleep {delay}ms")
            tape_lines.append(f'Type {repr(cmd["input"])}')
            tape_lines.append("Enter")
            # Simulate output by typing it (VHS runs real shell, so actual output appears)
            tape_lines.append("Sleep 500ms")

        # Hold on the final state
        tape_lines.append("Sleep 1000ms")

        tape_path.write_text("\n".join(tape_lines))

        subprocess.run(["vhs", str(tape_path)], check=True, cwd=tmpdir)

        if not raw_mp4.exists():
            raise RuntimeError(f"VHS did not produce output at {raw_mp4}")

        output_path = clips_dir / f"{index:02d}_terminal.mp4"
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(raw_mp4),
            "-vf", "crop=iw:iw*4/3,scale=900:1200:flags=lanczos",
            "-r", "30",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-an",
            str(output_path),
        ], check=True)

    return str(output_path.resolve())
