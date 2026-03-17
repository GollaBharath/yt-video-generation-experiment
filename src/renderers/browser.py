"""Browser renderer — injects HTML into chrome template, screenshots with Playwright -> 900x1200 MP4."""
import subprocess
import tempfile
from pathlib import Path

RENDERER_VERSION = "1"

TEMPLATE_PATH = Path(__file__).parent.parent.parent / "templates" / "browser_chrome.html"


def render(scene: dict, index: int, build_dir: str) -> str:
    """Render a browser scene to 900x1200 MP4.

    Returns the absolute path to the rendered clip.
    """
    from playwright.sync_api import sync_playwright  # lazy import — dep may not be installed

    build_path = Path(build_dir)
    clips_dir = build_path / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    content = scene["content"]
    url = content["url"]
    page_html = content.get("page_html", "")
    steps = content.get("steps", [])
    duration_ms = scene["duration_ms"]

    template_src = TEMPLATE_PATH.read_text()

    def _make_html(current_url: str, current_page_html: str) -> str:
        html = template_src
        # Escape backticks in page_html to prevent JS template literal breakage
        escaped_page_html = current_page_html.replace("`", "\\`").replace("\\", "\\\\").replace("${", "\\${")
        html = html.replace('"{{URL}}"', f'"{current_url}"')
        html = html.replace("`{{PAGE_HTML}}`", f"`{escaped_page_html}`")
        return html

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        if not steps:
            # Single static frame
            html_path = tmp / "page.html"
            html_path.write_text(_make_html(url, page_html))

            screenshot_path = tmp / "frame.png"
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page(viewport={"width": 900, "height": 1200})
                page.goto(f"file://{html_path}")
                page.screenshot(
                    path=str(screenshot_path),
                    full_page=False,
                    clip={"x": 0, "y": 0, "width": 900, "height": 1200},
                )
                browser.close()

            duration_s = duration_ms / 1000.0
            output_path = clips_dir / f"{index:02d}_browser.mp4"
            subprocess.run([
                "ffmpeg", "-y",
                "-loop", "1",
                "-i", str(screenshot_path),
                "-t", str(duration_s),
                "-r", "30",
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-an",
                str(output_path),
            ], check=True)

        else:
            # Multi-step: screenshot each step, crossfade between them
            frame_paths = []
            with sync_playwright() as p:
                browser = p.chromium.launch()
                bpage = browser.new_page(viewport={"width": 900, "height": 1200})

                # Initial frame
                html_path = tmp / "page_init.html"
                html_path.write_text(_make_html(url, page_html))
                bpage.goto(f"file://{html_path}")
                init_png = tmp / "frame_init.png"
                bpage.screenshot(
                    path=str(init_png),
                    full_page=False,
                    clip={"x": 0, "y": 0, "width": 900, "height": 1200},
                )
                frame_paths.append((init_png, steps[0].get("hold_ms", 1000)))

                for si, step in enumerate(steps):
                    step_url = step.get("url", url)
                    step_html_path = tmp / f"page_step{si}.html"
                    step_html_path.write_text(_make_html(step_url, step["page_html"]))
                    bpage.goto(f"file://{step_html_path}")
                    step_png = tmp / f"frame_step{si}.png"
                    bpage.screenshot(
                        path=str(step_png),
                        full_page=False,
                        clip={"x": 0, "y": 0, "width": 900, "height": 1200},
                    )
                    frame_paths.append((step_png, step["hold_ms"]))

                browser.close()

            # Build video from frames with xfade transitions
            # Simpler approach: concatenate held images with xfade
            clip_paths = []
            for fi, (fpath, hold_ms) in enumerate(frame_paths):
                hold_s = hold_ms / 1000.0
                fclip = tmp / f"clip_{fi}.mp4"
                subprocess.run([
                    "ffmpeg", "-y",
                    "-loop", "1", "-i", str(fpath),
                    "-t", str(hold_s),
                    "-r", "30",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
                    str(fclip),
                ], check=True)
                clip_paths.append(fclip)

            # Concat all step clips
            concat_list = tmp / "concat.txt"
            concat_list.write_text("\n".join(f"file '{p}'" for p in clip_paths))

            output_path = clips_dir / f"{index:02d}_browser.mp4"
            subprocess.run([
                "ffmpeg", "-y",
                "-f", "concat", "-safe", "0",
                "-i", str(concat_list),
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
                str(output_path),
            ], check=True)

    return str(output_path.resolve())
