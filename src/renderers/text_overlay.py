"""Text overlay renderer — scene dict -> 900x1200 MP4 via ffmpeg drawtext."""
import subprocess
from pathlib import Path

RENDERER_VERSION = "1"

# Minimum font size enforced for phone-screen legibility
MIN_FONT_SIZE = 56


def _escape_drawtext(text: str) -> str:
    """Escape text for use in ffmpeg drawtext filter value."""
    text = text.replace("\\", "\\\\")
    text = text.replace(":", "\\:")
    text = text.replace("'", "\\'")
    text = text.replace("%", "%%")
    return text


def render(scene: dict, index: int, build_dir: str) -> str:
    """Render a text_overlay scene to 900x1200 MP4.

    Returns the absolute path to the rendered clip.
    """
    build_path = Path(build_dir)
    clips_dir = build_path / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    content = scene["content"]
    text = content.get("text", "")
    font_size = max(content.get("font_size", 64), MIN_FONT_SIZE)
    color = content.get("color", "#ffffff")
    bg_color = content.get("bg_color", "#1a1a2e")
    position = content.get("position", "center")
    duration_ms = scene["duration_ms"]
    duration_s = duration_ms / 1000.0

    # Map position to y expression
    y_expr = {
        "center": "(h-text_h)/2",
        "top": "h*0.1",
        "bottom": "h*0.85-text_h",
    }.get(position, "(h-text_h)/2")

    # Strip alpha from bg_color if present (for lavfi color source, hex8 needs alpha channel)
    # ffmpeg lavfi color accepts #RRGGBB or #RRGGBBAA
    bg_color_ffmpeg = bg_color if bg_color.startswith("#") else "#" + bg_color

    escaped_text = _escape_drawtext(text)

    # Replace literal newlines with actual newline for drawtext
    escaped_text = escaped_text.replace("\\n", "\n")

    # Font color: strip leading # for ffmpeg color format (0xRRGGBB)
    font_color = color.lstrip("#")
    font_color = f"0x{font_color}"

    output_path = clips_dir / f"{index:02d}_text_overlay.mp4"

    # Build drawtext filter. Use a bundled font if available, else let ffmpeg choose.
    drawtext_filter = (
        f"drawtext=text='{escaped_text}'"
        f":fontsize={font_size}"
        f":fontcolor={font_color}"
        f":x=(w-text_w)/2"
        f":y={y_expr}"
        f":line_spacing=10"
    )

    filter_complex = (
        f"color=c={bg_color_ffmpeg}:s=900x1200:r=30[bg];"
        f"[bg]{drawtext_filter}[out]"
    )

    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", f"color=c={bg_color_ffmpeg}:s=900x1200:r=30:d={duration_s}",
        "-vf", drawtext_filter,
        "-t", str(duration_s),
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-an",
        str(output_path),
    ], check=True)

    return str(output_path.resolve())
