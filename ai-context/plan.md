# Video Generation Pipeline - System Design Plan

## 1. System Overview

A compiler-style pipeline that transforms a short technical script into a rendered 9:16 vertical video. The system is deterministic: the same input script always produces the same output video. No generative randomness, no real-time browser automation, no paid APIs.

```
Script (text) -> Brain (LLM/template) -> Scene Graph (JSON) -> Renderers -> Clips -> Assembly -> Final Video
```

The pipeline has six layers, each with a single responsibility and a well-defined interface. Every layer reads structured input and writes structured output to disk. No in-memory coupling between layers.

---

## 2. Component Breakdown

### 2.1 Brain Layer

**Responsibility:** Convert a plain-text script into a validated Scene Graph JSON file.

**Approach:** Use a local LLM (e.g., `ollama`) with a strict system prompt, JSON schema enforcement, and a few-shot example. The model name is read from `OLLAMA_MODEL` env var (default: `llama3:8b-instruct`; minimum: any 8B+ instruct model — pin this and never change it). The `ollama` API is called with `"format": "json"` to guarantee syntactically valid JSON before any schema validation occurs.

The output is validated against the schema immediately. **On failure, the brain re-prompts with the validation error appended (max 3 attempts total).** If all retries fail, the pipeline exits with the last error and preserves `build/brain_raw_output.json` for debugging.

**Alternative for determinism:** For maximum reproducibility, maintain a library of hand-written scene graph templates keyed by topic pattern. The LLM is only used when no template matches. Templates override LLM output.

**Key decision:** The Brain layer is the only non-deterministic component. Everything downstream is fully deterministic. This isolation is deliberate - it means you can hand-edit the scene graph JSON and bypass the Brain entirely.

### 2.2 Scene Graph

**Responsibility:** The central data contract. A JSON document that fully describes every frame of the video.

The scene graph is an ordered array of scenes. Each scene has:

- A type (`terminal`, `browser`, `diagram`, `text_overlay`)
- A duration in milliseconds
- Type-specific content payload
- Optional narration text (fed to TTS)

The scene graph is the **single source of truth**. If it's not in the scene graph, it doesn't exist in the video. No renderer makes creative decisions.

### 2.3 Rendering Layer

Four independent renderers, one per scene type. Each renderer:

- Reads a single scene object from the scene graph
- Produces a single video clip as a **900x1200 PNG-alpha frame sequence or transparent-background MP4**
- Is stateless - no knowledge of other scenes
- Writes output to a deterministic path: `build/clips/{scene_index}_{scene_type}.mp4`

**The 900x1200 render rectangle:** Renderers do NOT produce full-screen 1080x1920 video. They produce content at 900x1200 with a transparent or semi-transparent background. The Assembly layer composites this rectangle on top of a background video. This keeps rendered text/diagrams/terminals large and readable, occupying the center of the screen while a looping background video fills the full 1080x1920 canvas behind it.

**Terminal Renderer:**
Uses `vhs` (charmbracelet/vhs) to simulate terminal sessions. The scene content specifies commands with `delay_ms` values. VHS renders the tape at its **natural duration** — no attempt is made to pre-time the animation to match audio. Duration matching is handled entirely by the Assembly layer: if the clip runs short, its last frame is frozen until audio ends; if it runs long, the clip is sped up to fit. The renderer only crops/scales VHS output to 900x1200.

**Browser Renderer:**
Generates a static HTML page that simulates a browser chrome (address bar, tab bar) with content area. Uses **Playwright** (Python library, headless Chromium) to screenshot the page at 900x1200 — no X11 or Xvfb required. Converts the screenshot to an MP4 clip with `ffmpeg`. For animated transitions (e.g., page loading), use CSS animations baked into the HTML and capture frame-by-frame.

**Diagram Renderer:**
Uses `mermaid-cli` (`mmdc`) to render diagrams from Mermaid syntax embedded in the scene content. Produces a PNG, then `ffmpeg` scales it to fit within 900x1200 with configurable padding. **Only Mermaid is supported** — DOT/Graphviz has been dropped to reduce dependency surface and failure modes.

**Text Overlay Renderer:**
Uses `ffmpeg` drawtext filter to render text onto a semi-transparent or solid background at 900x1200. Supports title cards, section headers, and callout text. Font, size, color, and position are specified in the scene content. Text must be large enough to be legible on a phone screen.

### 2.4 Audio Layer

**Responsibility:** Convert narration text to speech audio files.

Uses `piper-tts` (local, offline, fast, free). Each scene with narration text produces a WAV file at `build/audio/{scene_index}.wav`. The audio duration may differ from the specified scene duration - the Assembly layer resolves this.

**Duration reconciliation:** If audio is longer than scene duration, the scene duration is extended to match. If audio is shorter, silence is padded. Audio is authoritative for pacing.

### 2.5 Assembly Layer

**Responsibility:** Composite rendered clips onto background video, mix audio, produce final output.

**Background video:** A video is selected from `backgrounds/registry.json` filtered by `meta.background_mood` from the scene graph, then picked by lowest `used_count` to ensure rotation. `used_count` and `last_used` are updated in the registry after a successful run. The background plays full-screen at 1080x1920 behind every scene. If shorter than total duration, it loops.

Steps:

1. Read the scene graph for ordering and scene types
2. Receive background video path from orchestrator (registry selection already done)
3. For each scene, **duration matching** between clip and audio:
   - Measure clip and audio durations
   - If clip shorter than audio: freeze-frame extend the last frame (natural-looking for all scene types — terminal holds on final state, diagram holds still, browser holds last page)
   - If clip longer than audio: speed up clip via `ffmpeg -vf setpts=PTS*(audio_dur/clip_dur)`. Log a warning if speedup ratio > 1.5x — this means the scene has too much visual content for its narration duration.
   - Audio is never pitched or time-stretched — speech quality is non-negotiable
4. Composite each duration-matched clip centered on the 1080x1920 canvas
5. Concatenate all composited scenes in order using `ffmpeg`
6. Mix the combined audio track
7. Output final video at `build/output/final.mp4`
8. Generate `build/output/captions.srt`: iterate scenes accumulating wall-clock offsets, emit SRT entries from `build/audio/{index}.json` timing files for `terminal`/`diagram`/`browser` scenes only. `text_overlay` scenes are skipped — their plain narration text is handled correctly by YouTube auto-captions.

All done with `ffmpeg`. No other tools needed in this layer.

### 2.6 Orchestration Layer

**Responsibility:** Execute the pipeline stages in order, manage the build directory, and handle errors.

Implemented as a Python script (`pipeline.py`). Manages:

- Acquiring/releasing a process lock (`/tmp/pipeline.lock` via `fcntl.flock`). Exits immediately if already running.
- Creating/cleaning the `build/` directory structure (`.cache/clips/` is never cleaned)
- Running the Brain layer
- Validating the scene graph
- **Running TTS and rendering in parallel** — both produce natural-duration outputs independently; duration reconciliation is deferred to assembly
- Running assembly after all clips and audio are ready
- Updating `backgrounds/registry.json` with usage data after a successful run
- Exit codes and error reporting

No job queue, no database, no daemon. TTS and rendering run as parallel independent phases. **Parallelism within each phase** (multiple scenes at once) is deferred to Phase 5 via `multiprocessing.Pool`; the MVP runs each phase's scenes sequentially.

---

## 3. Data Flow (Step-by-Step)

```
1. INPUT:      script.txt
2. BRAIN:      script.txt -> build/scene_graph.json  (retries up to 3x on schema failure)
3. VALIDATE:   build/scene_graph.json (schema + template ID cross-check)
4. PARALLEL:
   TTS:        scene_graph -> build/audio/00.wav + 00.json (tech scenes), 01.wav + 01.json ...
   RENDER:     scene_graph -> build/clips/00_terminal.mp4, 01_browser.mp4 ...  (natural durations)
5. BACKGROUND: Read backgrounds/registry.json, filter by meta.background_mood, pick lowest used_count
6. ASSEMBLE:   build/clips/* + build/audio/* + background
                -> per-scene duration matching (freeze-frame or speed-up)
                -> composite 900x1200 clips onto 1080x1920 background
                -> build/output/final.mp4
                -> build/output/captions.srt  (technical scenes only)
```

All intermediate artifacts are files on disk. Every stage can be re-run independently by providing its inputs. This makes debugging trivial: inspect any intermediate file.

---

## 4. Design Decisions and Tradeoffs

| Decision                                                              | Rationale                                                              | Tradeoff                               |
| --------------------------------------------------------------------- | ---------------------------------------------------------------------- | -------------------------------------- |
| JSON scene graph as central contract                                  | Inspectable, editable, versionable                                     | Verbose for complex scenes             |
| Local LLM for Brain                                                   | No API costs, works offline                                            | Lower quality than GPT-4, slower       |
| `ollama` JSON format mode + retry                                     | Eliminates syntax failures; handles occasional schema violations       | 3x retry cost in worst case            |
| `vhs` renders at natural duration; assembly reconciles timing         | Keeps renderer simple; avoids needing TTS before render                | Speedup ratio can exceed comfortable range if poorly authored |
| Duration matching in assembly: freeze-frame or speed-up video         | Audio speech quality preserved; visual sync is good enough             | >1.5x speedup looks slightly fast     |
| TTS and rendering run as parallel phases                              | Neither needs the other's output; maximum throughput                   | Assembly must handle any duration      |
| `piper-tts` for audio                                                 | Fully offline, fast, MIT licensed                                      | Voice quality below cloud TTS          |
| `playwright` for browser renderer                                     | Modern, maintained, headless Linux, no X11                             | Python dep, Chromium download          |
| Mermaid-only for diagrams                                             | Single toolchain, fewer failure modes                                  | No DOT/Graphviz support                |
| `ffmpeg` for assembly                                                 | Universal, scriptable, no dependencies                                 | Complex filtergraph construction       |
| SRT captions for technical scenes only                                | Auto-captions mangle tech terms; plain narration works fine            | Must upload SRT to YouTube manually    |
| 900x1200 render rectangle                                             | Content stays large and readable                                       | Compositing step required              |
| `backgrounds/registry.json` with mood tags + rotation tracking       | Contextual matching; prevents background repeat fatigue                | Registry must be maintained manually   |
| Files on disk between stages                                          | Debuggable, resumable pipeline                                         | Disk I/O overhead (negligible)         |
| No database                                                           | Simplicity for single-developer use                                    | No history/metadata tracking           |
| Audio duration is authoritative                                       | Natural speech pacing                                                  | Visual timing adapts to speech         |
| Cache in `.cache/clips/` (not `build/`)                               | `build/` can be freely cleaned; cache persists                         | Separate dir to manage                 |
| Lock file on pipeline entry                                           | Prevents double-runs from cron + manual                                | Requires clean exit to release lock    |

---

## 5. Failure Cases and Edge Cases

**Brain layer produces invalid JSON or schema-invalid output:**
`"format": "json"` on the ollama request guarantees syntactically valid JSON. Schema validation catches structural errors. On failure, the brain re-prompts with the validation error (max 3 attempts). If all attempts fail, the pipeline exits and preserves `build/brain_raw_output.json` for debugging.

**TTS produces silence or corrupt audio:**
Check WAV file duration after generation. If duration is 0 or file is under 1KB, flag the scene and halt.

**Scene duration mismatch:**
Handled by the Assembly layer's duration reconciliation. Not an error - it's expected.

**Renderer crashes (e.g., vhs not installed):**
Each renderer checks for its dependencies at startup and fails fast with a clear message listing what to install.

**Empty script:**
Brain layer rejects inputs under 10 characters. Not worth processing.

**Scene graph has zero scenes:**
Validation rejects empty scene arrays.

**Very long scripts (>2000 words):**
The Brain layer truncates to 2000 words and logs a warning. Long scripts produce too many scenes for a Short format video.

**ffmpeg composite fails (background + clip mismatch):**
Usually a framerate or codec mismatch between background video and rendered clips. All backgrounds should be pre-normalized to 1080x1920 H.264 30fps before being placed in `./backgrounds/`. Add a validation step that checks background files on first use and rejects non-conforming ones.

**No backgrounds available:**
Pipeline halts with a clear error if `./backgrounds/` is empty. Document minimum requirement: at least one conforming video file.

---

## 6. Scalability Considerations

**This system is designed for a single developer on a single machine.** Scalability is not a primary concern, but the architecture doesn't preclude it:

- **Parallel rendering:** Scenes are independent. Rendering can be parallelized across CPU cores trivially (GNU `parallel` or Python `multiprocessing`).
- **Caching:** Scene graphs can be hashed. If a scene hasn't changed, its clip doesn't need re-rendering. Cache lives in `.cache/clips/<sha256_of_scene_content>.mp4` — **not** in `build/`, which is cleaned on every run. Cache keys include a per-renderer `RENDERER_VERSION` string; bump it when renderer logic changes.
- **Template library:** As you produce more videos, common scene patterns (DNS lookup diagram, TCP handshake terminal) become reusable templates. Store these in `templates/` and reference them by ID in the scene graph.
- **Batch processing:** The orchestrator can loop over multiple scripts. No architectural changes needed.

The bottleneck will be rendering (especially VHS for terminal scenes). Caching eliminates redundant renders. For a single Short (30-60 seconds, 5-10 scenes), total pipeline time should be under 5 minutes on modest hardware.

---

## 7. Recommendations for Daily Production

These are not in the MVP but are the things that will determine whether you actually ship daily.

### Topic Queue

Maintain a plain-text file `queue/topics.txt`, one topic per line. The orchestrator pops the top topic, processes it, and moves it to `queue/done.txt` with a timestamp. This gives you a backlog you can fill in batches rather than thinking of topics at run time. Keep 30+ topics queued at all times.

### Metadata Generation

The Brain outputs `youtube_title`, `youtube_description`, `youtube_tags`, and `background_mood` as optional fields in the scene graph's `meta` block. The orchestrator extracts these into `build/metadata.json` at the end of the pipeline. **Both locations are authoritative by design**: the scene graph is the source, `build/metadata.json` is the consumer-friendly copy. The schema marks these fields as optional so hand-written scene graphs don't need them.

### Thumbnail Generation

Extract the first frame of the most visually interesting scene (usually a diagram or a terminal with clear output) and write it to `build/thumbnail.png`. Optionally, use `ffmpeg` to add a bold title text overlay on top. A consistent thumbnail template (same font, same color scheme) builds channel recognition over time.

### Quality Gate Before "Done"

Before the pipeline marks a video complete, run automated checks:

- Total video duration is between 30s and 59s (YouTube Shorts limit)
- Resolution is exactly 1080x1920 (verified via `ffprobe`)
- Audio is non-silent: mean volume > -30 dBFS (checked via `ffmpeg volumedetect`)
- Output file size > 1MB
- Scene count ≥ 3 (catches trivial Brain output)

If any check fails, the video is flagged but not deleted. The pipeline exits non-zero so you notice.

### Background Video Library

Rotate backgrounds deliberately. Tag each background file with a mood type: `dark_tech`, `neutral`, or `energetic`. The Brain outputs a `background_mood` field in the scene graph `meta` block. The orchestrator filters the background pool to files matching that mood tag before random selection. Over 100 videos you don't want 30% using the same background, and you don't want a high-energy loop behind a DNS diagram. Track which background was used in `build/metadata.json`.

### Cron / Scheduling

```
0 8 * * * cd /path/to/project && python pipeline.py --auto >> logs/pipeline.log 2>&1
```

The pipeline acquires a lock file (`/tmp/pipeline.lock` via `fcntl.flock`) on startup and releases it on exit (including error exit via `try/finally`). This prevents a slow run from overlapping with the next cron fire, or a manual `make auto` from conflicting with cron. `--auto` mode: pop from queue, generate, quality-gate, move to `done/`. Keep the upload step manual until the quality gate has proven reliable across 20+ videos.

### Voice Consistency

Pick one `piper-tts` voice model and never change it. Audience recognizes the voice. Switching voices mid-series damages that. Pin the exact model file in your project config.
