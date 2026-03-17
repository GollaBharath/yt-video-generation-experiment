"""Diagram renderer — Mermaid source -> 900x1200 MP4 via mmdc + ffmpeg."""
import subprocess
import tempfile
from pathlib import Path

RENDERER_VERSION = "1"


def render(scene: dict, index: int, build_dir: str) -> str:
    """Render a diagram scene to 900x1200 MP4.

    Returns the absolute path to the rendered clip.
    """
    build_path = Path(build_dir)
    clips_dir = build_path / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    content = scene["content"]
    diagram_source = content["diagram_source"]
    bg_color = content.get("bg_color", "#1a1a2e")
    duration_ms = scene["duration_ms"]
    duration_s = duration_ms / 1000.0

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        mmd_path = tmp / "diagram.mmd"
        png_path = tmp / "diagram.png"

        mmd_path.write_text(diagram_source)

        # Render Mermaid to PNG — transparent background, 900px wide
        subprocess.run([
            "mmdc",
            "-i", str(mmd_path),
            "-o", str(png_path),
            "-w", "900",
            "-b", "transparent",
        ], check=True)

        if not png_path.exists():
            raise RuntimeError(f"mmdc did not produce output at {png_path}")

        output_path = clips_dir / f"{index:02d}_diagram.mp4"

        # Scale PNG to fit 900x1200 with padding, then hold for duration
        subprocess.run([
            "ffmpeg", "-y",
            "-loop", "1",
            "-i", str(png_path),
            "-vf", (
                f"scale=900:1200:force_original_aspect_ratio=decrease,"
                f"pad=900:1200:(ow-iw)/2:(oh-ih)/2:color={bg_color}"
            ),
            "-t", str(duration_s),
            "-r", "30",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-an",
            str(output_path),
        ], check=True)

    return str(output_path.resolve())
