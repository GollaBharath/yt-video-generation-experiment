"""Audio module — narration text -> WAV via piper-tts + word timing via stable-whisper."""
import json
import os
import struct
import subprocess
import wave
from pathlib import Path


TECHNICAL_SCENE_TYPES = {"terminal", "diagram", "browser"}


def _wav_duration_ms(wav_path: str) -> int:
    """Return duration of a WAV file in milliseconds."""
    with wave.open(wav_path, "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return int(frames / rate * 1000)


def synthesize(text: str, output_path: str, scene_type: str, index: int, build_dir: str) -> int:
    """Synthesize narration text to WAV using piper-tts.

    For technical scene types (terminal, diagram, browser), also produces
    word-level timing JSON at build/audio/{index}.json via stable-whisper
    forced alignment.

    Returns audio duration in milliseconds.
    """
    piper_model = os.environ.get("PIPER_MODEL")
    if not piper_model:
        raise EnvironmentError(
            "PIPER_MODEL environment variable not set. "
            "Set it to the path of your piper .onnx voice model, e.g. "
            "PIPER_MODEL=/models/en_US-lessac-medium.onnx"
        )

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)

    # Synthesize WAV via piper
    proc = subprocess.run(
        ["piper", "--model", piper_model, "--output_file", str(output)],
        input=text.encode(),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"piper failed (exit {proc.returncode}):\n{proc.stderr.decode()}"
        )

    if not output.exists() or output.stat().st_size < 1024:
        raise RuntimeError(f"piper produced empty or missing output at {output}")

    duration = _wav_duration_ms(str(output))

    # Word-level timing for technical scenes only
    if scene_type in TECHNICAL_SCENE_TYPES:
        timing_path = Path(build_dir) / "audio" / f"{index:02d}.json"
        timing_path.parent.mkdir(parents=True, exist_ok=True)
        _produce_word_timing(str(output), text, str(timing_path))

    return duration


def _produce_word_timing(wav_path: str, transcript: str, timing_path: str) -> None:
    """Run stable-whisper forced alignment to produce word-level timestamps."""
    import stable_whisper  # lazy import — heavy dependency

    model = stable_whisper.load_model("base")
    result = model.align(wav_path, transcript, language="en")

    words = []
    for seg in result.segments:
        for word in seg.words:
            words.append({
                "word": word.word.strip(),
                "start": round(word.start, 3),
                "end": round(word.end, 3),
            })

    with open(timing_path, "w") as f:
        json.dump({"words": words}, f, indent=2)
