#!/usr/bin/env python3
"""Pipeline orchestrator — entry point for the video generation pipeline.

Usage:
    pipeline.py examples/google_dns.json              # Use existing scene graph (skip Brain)
    pipeline.py --scene-graph <path>                  # Explicit scene graph path
    pipeline.py --background <path>                   # Override background selection
    pipeline.py --scene N                             # Re-render only scene N

Phase 1: Brain is not yet implemented. Pass a scene graph directly.
"""
import argparse
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.resolve()
BUILD_DIR = PROJECT_ROOT / "build"
CACHE_DIR = PROJECT_ROOT / ".cache" / "clips"
LOCK_FILE = Path("/tmp/pipeline.lock")


# ---------------------------------------------------------------------------
# Dependency check
# ---------------------------------------------------------------------------

REQUIRED_TOOLS = ["ffmpeg", "ffprobe", "vhs", "piper", "mmdc"]


def check_dependencies() -> None:
    missing = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
    if missing:
        for tool in missing:
            install_hints = {
                "ffmpeg": "apt install ffmpeg  or  brew install ffmpeg",
                "ffprobe": "included with ffmpeg",
                "vhs": "go install github.com/charmbracelet/vhs@latest",
                "piper": "download binary from https://github.com/rhasspy/piper/releases",
                "mmdc": "npm install -g @mermaid-js/mermaid-cli",
            }
            hint = install_hints.get(tool, "see project README")
            print(f"ERROR: '{tool}' not found in PATH. Install: {hint}", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Build directory management
# ---------------------------------------------------------------------------

def setup_build_dir() -> None:
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    for subdir in ["clips", "audio", "output"]:
        (BUILD_DIR / subdir).mkdir(parents=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Background selection
# ---------------------------------------------------------------------------

def select_background(override: str | None, mood: str | None) -> str:
    if override:
        if not Path(override).exists():
            print(f"ERROR: background file not found: {override}", file=sys.stderr)
            sys.exit(1)
        return str(Path(override).resolve())

    registry_path = PROJECT_ROOT / "backgrounds" / "registry.json"
    if not registry_path.exists():
        print("ERROR: backgrounds/registry.json not found", file=sys.stderr)
        sys.exit(1)

    with open(registry_path) as f:
        registry = json.load(f)

    entries = registry.get("backgrounds", [])
    if not entries:
        print("ERROR: backgrounds/registry.json has no entries", file=sys.stderr)
        sys.exit(1)

    # Filter by mood if specified
    if mood:
        filtered = [e for e in entries if e.get("mood") == mood]
        if not filtered:
            print(f"WARNING: no backgrounds with mood '{mood}', using any available")
            filtered = entries
    else:
        filtered = entries

    # Pick lowest used_count
    filtered.sort(key=lambda e: (e.get("used_count", 0),))
    chosen = filtered[0]

    bg_path = PROJECT_ROOT / "backgrounds" / chosen["file"]
    if not bg_path.exists():
        print(f"ERROR: background file not found: {bg_path}", file=sys.stderr)
        sys.exit(1)

    return str(bg_path.resolve())


def update_background_registry(bg_path: str) -> None:
    registry_path = PROJECT_ROOT / "backgrounds" / "registry.json"
    with open(registry_path) as f:
        registry = json.load(f)

    from datetime import datetime, timezone
    for entry in registry["backgrounds"]:
        full = str((PROJECT_ROOT / "backgrounds" / entry["file"]).resolve())
        if full == bg_path:
            entry["used_count"] = entry.get("used_count", 0) + 1
            entry["last_used"] = datetime.now(timezone.utc).isoformat()
            break

    with open(registry_path, "w") as f:
        json.dump(registry, f, indent=2)


# ---------------------------------------------------------------------------
# Scene graph loading + word count pre-check
# ---------------------------------------------------------------------------

def load_and_validate_scene_graph(path: str) -> dict:
    from src.validate import validate
    errors = validate(path)
    if errors:
        for e in errors:
            print(f"Validation error: {e}", file=sys.stderr)
        sys.exit(1)

    with open(path) as f:
        return json.load(f)


def word_count_precheck(graph: dict) -> None:
    total = sum(
        len(scene.get("narration", "").split())
        for scene in graph.get("scenes", [])
    )
    estimated_s = total / 140 * 60  # 140 wpm
    if total > 120:
        print(
            f"WARNING: {total} total narration words (~{estimated_s:.0f}s estimated speech). "
            "Quality gate may fail if output exceeds 59s."
        )


# ---------------------------------------------------------------------------
# Caching helpers
# ---------------------------------------------------------------------------

def scene_cache_key(scene: dict, renderer_version: str) -> str:
    payload = json.dumps(scene, sort_keys=True) + renderer_version
    return hashlib.sha256(payload.encode()).hexdigest()


def get_renderer_version(scene_type: str) -> str:
    mod_map = {
        "terminal": "src.renderers.terminal",
        "browser": "src.renderers.browser",
        "diagram": "src.renderers.diagram",
        "text_overlay": "src.renderers.text_overlay",
    }
    import importlib
    mod = importlib.import_module(mod_map[scene_type])
    return getattr(mod, "RENDERER_VERSION", "1")


# ---------------------------------------------------------------------------
# Rendering dispatch
# ---------------------------------------------------------------------------

def render_scene(scene: dict, index: int) -> str:
    scene_type = scene["type"]
    renderer_version = get_renderer_version(scene_type)
    cache_key = scene_cache_key(scene, renderer_version)
    cached = CACHE_DIR / f"{cache_key}.mp4"

    clip_name_map = {
        "terminal": f"{index:02d}_terminal.mp4",
        "browser": f"{index:02d}_browser.mp4",
        "diagram": f"{index:02d}_diagram.mp4",
        "text_overlay": f"{index:02d}_text_overlay.mp4",
    }
    dest = BUILD_DIR / "clips" / clip_name_map[scene_type]

    if cached.exists():
        print(f"  [cache hit] scene {index} ({scene_type})")
        shutil.copy2(str(cached), str(dest))
        return str(dest.resolve())

    print(f"  [render] scene {index} ({scene_type})")
    import importlib
    mod = importlib.import_module(f"src.renderers.{scene_type}")
    output = mod.render(scene, index, str(BUILD_DIR))

    # Populate cache
    shutil.copy2(output, str(cached))
    return output


# ---------------------------------------------------------------------------
# TTS dispatch
# ---------------------------------------------------------------------------

def synthesize_scene_audio(scene: dict, index: int) -> int | None:
    """Synthesize TTS for a scene. Returns duration_ms or None if no narration."""
    narration = scene.get("narration", "").strip()
    if not narration:
        return None

    from src.audio import synthesize
    wav_path = BUILD_DIR / "audio" / f"{index:02d}.wav"
    duration_ms = synthesize(
        text=narration,
        output_path=str(wav_path),
        scene_type=scene["type"],
        index=index,
        build_dir=str(BUILD_DIR),
    )
    print(f"  [tts] scene {index}: {duration_ms}ms")
    return duration_ms


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def run_pipeline(
    scene_graph_path: str,
    background_override: str | None = None,
    scene_only: int | None = None,
) -> None:
    print("==> Checking dependencies")
    check_dependencies()

    print("==> Loading and validating scene graph")
    graph = load_and_validate_scene_graph(scene_graph_path)
    word_count_precheck(graph)

    mood = graph.get("meta", {}).get("background_mood")
    background_path = select_background(background_override, mood)
    print(f"==> Background: {background_path}")

    if scene_only is None:
        print("==> Setting up build directory")
        setup_build_dir()
    else:
        print(f"==> Re-rendering only scene {scene_only}")

    scenes = graph["scenes"]

    print("==> TTS synthesis")
    for i, scene in enumerate(scenes):
        if scene_only is not None and i != scene_only:
            continue
        synthesize_scene_audio(scene, i)

    print("==> Rendering scenes")
    for i, scene in enumerate(scenes):
        if scene_only is not None and i != scene_only:
            continue
        render_scene(scene, i)

    print("==> Assembling final video")
    from src.assembly import assemble
    final_path = assemble(scene_graph_path, str(BUILD_DIR), background_path)

    update_background_registry(background_path)

    print(f"==> Done: {final_path}")
    _quality_gate(final_path, graph)


def _quality_gate(final_path: str, graph: dict) -> None:
    print("==> Quality gate")
    failed = []

    # Duration
    result = subprocess.run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        final_path,
    ], capture_output=True, text=True)
    if result.returncode == 0:
        duration = float(result.stdout.strip())
        if not (30 <= duration <= 59):
            failed.append(f"Duration {duration:.1f}s not in [30, 59]s")
    else:
        failed.append("Could not probe output duration")

    # Resolution
    result = subprocess.run([
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "csv=p=0",
        final_path,
    ], capture_output=True, text=True)
    if result.returncode == 0:
        parts = result.stdout.strip().split(",")
        if len(parts) == 2:
            w, h = int(parts[0]), int(parts[1])
            if (w, h) != (1080, 1920):
                failed.append(f"Resolution {w}x{h} != 1080x1920")
    else:
        failed.append("Could not probe resolution")

    # File size
    size = Path(final_path).stat().st_size
    if size < 1_000_000:
        failed.append(f"File size {size} bytes < 1MB")

    # Scene count
    if len(graph.get("scenes", [])) < 3:
        failed.append("Scene count < 3")

    # Audio non-silent
    result = subprocess.run([
        "ffmpeg", "-i", final_path,
        "-af", "volumedetect",
        "-f", "null", "-",
    ], capture_output=True, text=True)
    for line in result.stderr.splitlines():
        if "mean_volume" in line:
            mean_vol = float(line.split("mean_volume:")[1].split("dB")[0].strip())
            if mean_vol < -30:
                failed.append(f"Audio mean volume {mean_vol:.1f} dBFS < -30 dBFS")
            break

    if failed:
        print("Quality gate FAILED:", file=sys.stderr)
        for f in failed:
            print(f"  - {f}", file=sys.stderr)
        sys.exit(1)
    else:
        print("Quality gate PASSED")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Video generation pipeline")
    parser.add_argument(
        "scene_graph",
        nargs="?",
        help="Path to scene graph JSON (Phase 1: required)",
    )
    parser.add_argument(
        "--scene-graph",
        dest="scene_graph_flag",
        metavar="PATH",
        help="Explicit path to scene graph JSON",
    )
    parser.add_argument(
        "--background",
        metavar="PATH",
        help="Override background video selection",
    )
    parser.add_argument(
        "--scene",
        type=int,
        metavar="N",
        help="Re-render only scene N (0-based index)",
    )
    args = parser.parse_args()

    sg_path = args.scene_graph_flag or args.scene_graph
    if not sg_path:
        parser.error("A scene graph JSON path is required in Phase 1")

    if not Path(sg_path).exists():
        print(f"ERROR: scene graph not found: {sg_path}", file=sys.stderr)
        sys.exit(1)

    # Acquire lock
    lock_fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("ERROR: pipeline is already running (lock file held)", file=sys.stderr)
        sys.exit(1)

    try:
        run_pipeline(
            scene_graph_path=sg_path,
            background_override=args.background,
            scene_only=args.scene,
        )
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


if __name__ == "__main__":
    main()
