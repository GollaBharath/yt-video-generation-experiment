# Video Generation Pipeline - Architecture Definition

## 1. Directory Structure

```
yt-video-generation-experiment/
├── pipeline.py                  # Orchestrator entry point
├── Makefile                     # Top-level entry points: make video, make auto, make dry-run
├── schemas/
│   └── scene_graph.schema.json  # JSON Schema for scene graph validation
├── src/
│   ├── brain.py                 # Script -> Scene Graph (LLM)
│   ├── validate.py              # Scene Graph schema validation
│   ├── renderers/
│   │   ├── terminal.py          # Terminal scene -> 900x1200 MP4 clip
│   │   ├── browser.py           # Browser scene -> 900x1200 MP4 clip
│   │   ├── diagram.py           # Diagram scene -> 900x1200 MP4 clip
│   │   └── text_overlay.py      # Text overlay scene -> 900x1200 MP4 clip
│   ├── audio.py                 # Narration text -> WAV (piper-tts)
│   └── assembly.py              # Clips + audio + background -> final 1080x1920 video
├── backgrounds/                 # Background videos (1080x1920, H.264, 30fps, pre-normalized)
│   ├── city_night_01.mp4
│   └── ...
├── templates/
│   ├── registry.json            # Template ID -> fragment mapping
│   ├── browser_chrome.html      # Browser simulation HTML template (900px wide)
│   └── fragments/               # Reusable scene graph fragments
│       ├── dns_lookup.json
│       ├── tcp_handshake.json
│       └── ...
├── queue/
│   ├── topics.txt               # Pending topics, one per line
│   └── done.txt                 # Completed topics with timestamps
├── examples/
│   ├── google_dns.txt           # Example input script
│   └── google_dns.json          # Example hand-written scene graph
├── logs/
│   └── pipeline.log             # Execution log (gitignored)
├── .cache/
│   └── clips/                   # Content-addressed clip cache: <scene_hash>.mp4 (gitignored, persists across runs)
├── build/                       # Generated at runtime (gitignored, cleaned on each run)
│   ├── scene_graph.json         # Output of Brain layer
│   ├── brain_raw_output.json    # Raw LLM response (debug)
│   ├── metadata.json            # YouTube title, description, tags, background used
│   ├── clips/                   # Rendered video clips per scene (900x1200 each)
│   │   ├── 00_text_overlay.mp4
│   │   ├── 01_terminal.mp4
│   │   ├── 02_diagram.mp4
│   │   └── ...
│   ├── audio/                   # TTS audio per scene
│   │   ├── 00.wav
│   │   ├── 01.wav
│   │   └── ...
│   ├── thumbnail.png            # Auto-generated thumbnail
│   └── output/
│       └── final.mp4            # Final assembled video (1080x1920)
└── .gitignore                   # Ignores build/, logs/
```

---

## 2. Module Definitions

### 2.1 Orchestrator (`pipeline.py`)

**Responsibility:** Execute the full pipeline in order. Manage the `build/` directory.

**Interface:**

```
CLI Arguments:
  pipeline.py <script_path>              # Full pipeline from script
  pipeline.py --scene-graph <path>       # Skip Brain, use existing scene graph
  pipeline.py --scene N                  # Re-render only scene N
  pipeline.py --dry-run                  # Brain + validate only
  pipeline.py --background <path>        # Use specific background video
  pipeline.py --auto                     # Pop from queue/topics.txt, run, archive
```

**Execution order:**

1. Acquire lock file (`/tmp/pipeline.lock` via `fcntl.flock`). Exit immediately if already locked — prevents concurrent cron + manual runs from corrupting `build/`.
2. Clean/create `build/` directory tree. `.cache/clips/` is NOT cleaned — it persists across runs.
3. Check all external dependencies exist (`ffmpeg`, `vhs`, `piper`, `mmdc`)
4. Verify `./backgrounds/registry.json` exists and has at least one entry matching the required mood
5. Run Brain (or copy provided scene graph)
6. Validate scene graph (schema + template IDs)
7. **Run TTS and Rendering in parallel** — both phases are independent and produce their natural-duration outputs. Neither needs to wait for the other.
   - TTS: for each scene with narration, synthesize WAV + timing JSON (technical scenes only)
   - Render: for each scene, dispatch to appropriate renderer; check cache first
8. Run Assembly (duration matching per scene, composite, mix audio, generate captions.srt)
9. Run quality gate (see definition below)
10. Write `build/metadata.json`; update `backgrounds/registry.json` (`last_used`, `used_count` for selected background)
11. Generate `build/thumbnail.png`
12. Report success + output path
13. Release lock file

**`--scene N` behavior:** When re-rendering a single scene, skip steps 1–5 (build dir is NOT cleaned), re-render only scene N, then re-run assembly with the existing clips for all other scenes. Existing clips and WAV files for other scenes must be present in `build/`.

**Background selection:** Read `backgrounds/registry.json`. Filter entries by `mood` matching `meta.background_mood`. From the filtered set, pick the entry with the lowest `used_count` (break ties randomly). This ensures rotation across the library before any background repeats. If `--background <path>` is provided, skip registry lookup and use that file directly.

```json
// backgrounds/registry.json schema
{
	"backgrounds": [
		{
			"file": "dark_tech_01.mp4", // relative path within backgrounds/
			"mood": "dark_tech", // "dark_tech" | "neutral" | "energetic"
			"used_count": 0,
			"last_used": null // ISO 8601 date string or null
		}
	]
}
```

**Quality gate definition:**

- Output duration: 30–59 seconds (YouTube Shorts limit)
- Resolution: exactly 1080x1920 (checked via `ffprobe`)
- Audio present and non-silent: mean volume > -30 dBFS (checked via `ffmpeg volumedetect`)
- File size: > 1MB
- Scene count: ≥ 3 scenes in the scene graph (catches trivial Brain output)

If any check fails, the video is flagged and preserved but the pipeline exits non-zero.

**Caching:** Before dispatching a renderer for scene N, compute `sha256(json.dumps(scene, sort_keys=True))`. If `.cache/clips/<hash>.mp4` exists, copy it to `build/clips/` and skip rendering. Cache key includes a `RENDERER_VERSION` string defined per renderer module; bump it whenever renderer logic changes to force invalidation.

**Error handling:** Any non-zero exit from a substep halts the pipeline. Stderr is logged. Exit code propagates. Lock file is released on exit (including error exit) via `try/finally`.

---

### 2.2 Brain (`src/brain.py`)

**Responsibility:** Convert script text to scene graph JSON.

**Interface:**

```
Input:  script text (string, read from file)
Output: build/scene_graph.json
        build/brain_raw_output.json (raw LLM response)
```

**Behavior:**

1. Read script from file
2. Reject if < 10 chars or > 2000 words
3. Construct LLM prompt: system prompt + schema + few-shot examples + topic. The system prompt must include explicit word-count constraints: **90–120 total narration words across all scenes** (piper speaks at ~140 words/min; 120 words ≈ 51 seconds, safely under the 59s quality gate). Embed this rule in the system prompt, not as a post-hoc check — the LLM must count words before outputting. See `ai-context/brain_prompt_template.md` for the full prompt.
4. Before dispatching to the renderer, the orchestrator also runs a word-count pre-check on the validated scene graph: sum all narration fields, log a warning if total exceeds 120 words. This catches edge cases where the LLM acknowledged the constraint but still violated it.
5. Call `ollama` HTTP API at `http://localhost:11434/api/generate` with `"format": "json"` to enforce syntactically valid JSON output
6. Extract and parse JSON from response
7. Write raw response to `build/brain_raw_output.json`
8. Validate parsed JSON against schema (call validate.py logic directly)
9. On validation failure: re-prompt with the schema error appended. Retry up to **3 times total**. If all retries fail, exit with last error and preserve raw output for debugging.
10. Write validated JSON to `build/scene_graph.json`

**Dependencies:** `ollama` running locally with a pulled model. Model name read from `OLLAMA_MODEL` env var (default: `llama3:8b-instruct`). Minimum recommended: any 8B+ instruct model. Pin the model name in project config to ensure consistency across runs.

---

### 2.3 Validator (`src/validate.py`)

**Responsibility:** Validate scene graph JSON against the schema.

**Interface:**

```
Input:  build/scene_graph.json
        schemas/scene_graph.schema.json
Output: exit code 0 (valid) or exit code 1 + error message (invalid)
```

**Behavior:** Two-pass validation:

1. Schema validation: validate JSON against `schemas/scene_graph.schema.json` using `jsonschema`. Reports all errors, not just the first.
2. Template ID validation (if any scene references a template): check every template ID against `templates/registry.json`. Report any IDs that don't exist.

Both passes must succeed. Exit code 0 (valid) or exit code 1 + all error messages (invalid).

**Dependencies:** Python `jsonschema` library.

---

### 2.4 Terminal Renderer (`src/renderers/terminal.py`)

**Responsibility:** Render a terminal scene to an MP4 clip.

**Interface:**

```
Input:  scene object (from scene graph)
Output: build/clips/{index}_terminal.mp4
```

**Behavior:**

1. Extract `commands` array from scene content
2. Generate a `.tape` file for VHS using `delay_ms` values from each command as-is:
   - Set terminal dimensions (cols/rows tuned so output fills 900px width at chosen font size). At FontSize 20 (JetBrains Mono, the VHS embedded font), char advance ≈ 12px — use `Set Width 75` as the starting calibration point.
   - Set font size to 20px minimum — must be legible at phone screen size
   - Set theme (dark)
   - `Set Margin 0` — eliminates the outer shadow/gradient zone so ffmpeg has a clean rectangular frame to crop
   - `Set BorderRadius 0` — rectangular terminal, no rounded corners (rounded corners produce composited shadows that confuse the crop step)
   - `Set Padding 4` — small inner padding keeps text from touching the frame edge
   - Always prepend these env lines to every tape to prevent the pipeline from hanging if any command triggers a pager:
     ```
     Env PAGER cat
     Env GIT_PAGER cat
     Env MANPAGER cat
     ```
   - Type each command with its `delay_ms` between them, show output
3. Run `vhs` on the tape file -> produces raw MP4 at its **natural duration** (driven purely by tape timings)
4. Post-process with `ffmpeg`:
   - Crop/scale output to exactly 900x1200 — content fills the frame, no empty padding
   - 30fps, H.264, yuv420p
   - **Do not trim or pad here** — duration matching against audio happens in assembly

**Dependencies:** `vhs`, `ffmpeg`

---

### 2.5 Browser Renderer (`src/renderers/browser.py`)

**Responsibility:** Render a simulated browser view to an MP4 clip.

**Interface:**

```
Input:  scene object (from scene graph)
Output: build/clips/{index}_browser.mp4
```

**Behavior:**

1. Load `templates/browser_chrome.html` (designed at 900px wide)
2. Inject scene data: URL in address bar, HTML content in page area
3. Write populated HTML to temp file
4. Screenshot with **Playwright** (Python `playwright` library, headless Chromium): `page.screenshot(path=..., full_page=False, clip={"x":0,"y":0,"width":900,"height":1200})`
5. Convert static image to video clip with `ffmpeg` (hold for `scene.duration_ms`)
6. If scene has `steps` (multiple states), render each step as a frame and crossfade using `ffmpeg` xfade filter
7. Output at 900x1200, 30fps, H.264, yuv420p

**Dependencies:** `playwright` Python package (`pip install playwright && playwright install chromium`), `ffmpeg`

**Note:** Playwright requires no X11 or `Xvfb`. It runs fully headless on Linux.

---

### 2.6 Diagram Renderer (`src/renderers/diagram.py`)

**Responsibility:** Render a diagram to an MP4 clip.

**Interface:**

```
Input:  scene object (from scene graph)
Output: build/clips/{index}_diagram.mp4
```

**Behavior:**

1. Extract `diagram_source` from scene content (Mermaid syntax only)
2. Render to PNG via `mmdc -i input.mmd -o output.png -w 900 -b transparent`
3. Scale PNG to fit within 900x1200 with `ffmpeg` (`scale=900:1200:force_original_aspect_ratio=decrease,pad=900:1200:(ow-iw)/2:(oh-ih)/2:color=<bg_color>`)
4. Hold for `scene.duration_ms`
5. Output at 900x1200, 30fps, H.264, yuv420p

**Dependencies:** `mermaid-cli` (`mmdc`), `ffmpeg`

**Note:** Only Mermaid is supported. DOT/Graphviz support has been dropped to reduce the dependency surface and the number of failure modes. Mermaid covers flowcharts, sequence diagrams, network diagrams, and ER diagrams — sufficient for all planned content types.

---

### 2.7 Text Overlay Renderer (`src/renderers/text_overlay.py`)

**Responsibility:** Render text on a solid background to an MP4 clip.

**Interface:**

```
Input:  scene object (from scene graph)
Output: build/clips/{index}_text_overlay.mp4
```

**Behavior:**

1. Extract text, font_size, color, bg_color, position from scene content
2. **Escape all text for `ffmpeg drawtext`** before constructing the filter expression:
   - Replace `\` → `\\`
   - Replace `:` → `\:`
   - Replace `'` → `'\''`
   - Replace `%` → `%%`
     This is mandatory — unescaped colons (e.g. in `localhost:8080`, `key: value`, `HTTP: HyperText...`) will silently corrupt or crash the drawtext filter.
3. Use `ffmpeg` lavfi to generate:
   - Color source at 900x1200 for `bg_color`
   - Drawtext filter with specified font, size, color, position, escaped text
   - Minimum font_size of 56 enforced — smaller is unreadable at phone scale
4. Output clip at `scene.duration_ms`, 900x1200, 30fps, H.264, yuv420p

**Dependencies:** `ffmpeg`, a bundled font file (e.g., Inter or JetBrains Mono)

---

### 2.8 Audio (`src/audio.py`)

**Responsibility:** Convert narration text to speech.

**Interface:**

```
Input:  narration text (string), output path
Output: build/audio/{index}.wav
```

**Behavior:**

1. Pipe text to `piper` CLI: `piper --model $PIPER_MODEL --output_file <path>.wav`
2. Verify output file exists and is > 1KB
3. Return audio duration in milliseconds (read from WAV header)
4. If scene type is `terminal`, `diagram`, or `browser`: produce word-level timing at `build/audio/{index}.json` for SRT caption generation. Piper does not expose timing data — use a two-step approach:
   - Step 1: piper synthesizes the WAV (already done above)
   - Step 2: run the WAV through `stable-whisper` in forced-alignment mode, passing the original narration text as the known transcript. Because the audio is clean noiseless TTS output against a known transcript, alignment is near 100% accurate.
   - Write word timestamps: `{"words": [{"word": str, "start": float, "end": float}, ...]}`
     `text_overlay` scenes are excluded — YouTube auto-captions handle plain narration text reliably.

**Dependencies:** `piper-tts` binary + voice model `.onnx` file. Model path read from `PIPER_MODEL` environment variable (e.g. `PIPER_MODEL=/models/en_US-lessac-medium.onnx`). Pin the model in project config — never swap the model after publishing the first video; the audience recognizes the voice.

---

### 2.9 Assembly (`src/assembly.py`)

**Responsibility:** Composite 900x1200 rendered clips onto a background video, match clip durations to audio, mix audio, produce final 1080x1920 output. Generate SRT captions for technical scenes.

**Interface:**

```
Input:  build/scene_graph.json, build/clips/*, build/audio/*, backgrounds/<selected>.mp4
Output: build/output/final.mp4
        build/output/captions.srt  (covers terminal/diagram/browser scenes only)
```

**Behavior:**

1. Read scene graph for scene order and scene types
2. Receive selected background video path (passed by orchestrator)
3. For each scene, perform **duration matching** between the rendered clip and the TTS audio:
   - Measure `clip_dur` via `ffprobe`
   - Measure `audio_dur` from WAV header
   - Compute `effective_dur = max(clip_dur, audio_dur)`
   - **If clip is shorter than audio** (most common with VHS): freeze-frame extend the last frame using `ffmpeg -vf tpad=stop_mode=clone:stop_duration=<N>`. The terminal animation plays through naturally, then holds on the final state.
   - **If clip is longer than audio** (VHS ran long): speed up the clip using `ffmpeg -vf setpts=PTS*(audio_dur/clip_dur)`. This is frame-rate-preserving and invisible to the viewer at ratios up to ~1.5x. If ratio exceeds 1.5x, log a warning — the scene has too many commands for its narration.
   - Audio is never sped up or slowed down — speech quality is preserved.
4. Build ffmpeg filtergraph:
   - Decode background video from registry, loop as needed to cover total duration, scale to 1080x1920
   - For each scene segment: overlay the duration-matched 900x1200 clip centered on the 1080x1920 canvas
     - X offset: `(1080 - 900) / 2 = 90`
     - Y offset: `(1920 - 1200) / 2 = 360`
   - Optional: add a semi-transparent dark rect behind each clip for contrast against the background
5. Concatenate all scene segments in order
6. Mix all audio files sequentially into a single audio track
7. Write to `build/output/final.mp4`: 1080x1920, H.264, AAC audio, 30fps, yuv420p
8. **Generate `build/output/captions.srt`**: iterate scenes in order, accumulating wall-clock timestamp offsets. For each scene of type `terminal`, `diagram`, or `browser` that has `build/audio/{index}.json` timing data, emit SRT entries with correct absolute timestamps (offset by sum of all preceding scenes' effective durations). Skip `text_overlay` scenes.

**Dependencies:** `ffmpeg`

---

## 3. Data Contracts

### 3.1 Scene Graph JSON Schema

```json
{
	"$schema": "https://json-schema.org/draft/2020-12/schema",
	"title": "SceneGraph",
	"type": "object",
	"required": ["meta", "scenes"],
	"additionalProperties": false,
	"properties": {
		"meta": {
			"type": "object",
			"required": ["title", "resolution", "fps"],
			"additionalProperties": false,
			"properties": {
				"title": { "type": "string", "minLength": 1 },
				"resolution": {
					"type": "object",
					"required": ["width", "height"],
					"properties": {
						"width": { "type": "integer", "const": 1080 },
						"height": { "type": "integer", "const": 1920 }
					}
				},
				"fps": { "type": "integer", "const": 30 },
				"youtube_title": {
					"type": "string",
					"maxLength": 60,
					"description": "Auto-generated by Brain. Search-optimized."
				},
				"youtube_description": {
					"type": "string",
					"description": "2-3 sentence description + hashtags."
				},
				"youtube_tags": { "type": "array", "items": { "type": "string" } },
				"background_mood": {
					"type": "string",
					"enum": ["dark_tech", "neutral", "energetic"],
					"description": "Suggested background category. Orchestrator uses this to filter background pool."
				}
			}
		},
		"scenes": {
			"type": "array",
			"minItems": 3,
			"maxItems": 30,
			"items": {
				"type": "object",
				"required": ["type", "duration_ms", "content"],
				"properties": {
					"type": {
						"type": "string",
						"enum": ["terminal", "browser", "diagram", "text_overlay"]
					},
					"duration_ms": {
						"type": "integer",
						"minimum": 500,
						"maximum": 30000
					},
					"narration": {
						"type": "string",
						"description": "Text to be spoken by TTS for this scene. If omitted, scene has no narration."
					},
					"content": { "type": "object" }
				},
				"allOf": [
					{
						"if": {
							"properties": { "type": { "const": "terminal" } },
							"required": ["type"]
						},
						"then": {
							"properties": {
								"content": { "$ref": "#/$defs/terminal_content" }
							}
						}
					},
					{
						"if": {
							"properties": { "type": { "const": "browser" } },
							"required": ["type"]
						},
						"then": {
							"properties": { "content": { "$ref": "#/$defs/browser_content" } }
						}
					},
					{
						"if": {
							"properties": { "type": { "const": "diagram" } },
							"required": ["type"]
						},
						"then": {
							"properties": { "content": { "$ref": "#/$defs/diagram_content" } }
						}
					},
					{
						"if": {
							"properties": { "type": { "const": "text_overlay" } },
							"required": ["type"]
						},
						"then": {
							"properties": {
								"content": { "$ref": "#/$defs/text_overlay_content" }
							}
						}
					}
				]
			}
		}
	},
	"$defs": {
		"terminal_content": {
			"type": "object",
			"required": ["commands"],
			"additionalProperties": false,
			"properties": {
				"commands": {
					"type": "array",
					"items": {
						"type": "object",
						"required": ["input"],
						"properties": {
							"input": {
								"type": "string",
								"description": "The command to type"
							},
							"output": {
								"type": "string",
								"description": "The simulated output"
							},
							"delay_ms": { "type": "integer", "minimum": 0, "default": 500 }
						}
					}
				},
				"prompt": { "type": "string", "default": "$ " },
				"theme": { "type": "string", "default": "dark" }
			}
		},
		"browser_content": {
			"type": "object",
			"required": ["url", "page_html"],
			"additionalProperties": false,
			"properties": {
				"url": { "type": "string", "description": "URL shown in address bar" },
				"page_html": {
					"type": "string",
					"description": "HTML content for the page body"
				},
				"steps": {
					"type": "array",
					"description": "Optional multi-step animation. Each step replaces page_html.",
					"items": {
						"type": "object",
						"required": ["page_html", "hold_ms"],
						"properties": {
							"page_html": { "type": "string" },
							"url": { "type": "string" },
							"hold_ms": { "type": "integer", "minimum": 100 }
						}
					}
				}
			}
		},
		"diagram_content": {
			"type": "object",
			"required": ["diagram_source", "diagram_format"],
			"additionalProperties": false,
			"properties": {
				"diagram_source": {
					"type": "string",
					"description": "Mermaid source code"
				},
				"diagram_format": { "type": "string", "enum": ["mermaid"] },
				"bg_color": { "type": "string", "default": "#1a1a2e" },
				"padding": { "type": "integer", "default": 80 }
			}
		},
		"text_overlay_content": {
			"type": "object",
			"required": ["text"],
			"additionalProperties": false,
			"properties": {
				"text": { "type": "string" },
				"font_size": { "type": "integer", "default": 64, "minimum": 56 },
				"color": { "type": "string", "default": "#ffffff" },
				"bg_color": {
					"type": "string",
					"default": "#1a1a2e",
					"description": "Background color for the 900x1200 render rectangle. Use semi-transparent hex (e.g. #1a1a2ecc) for scrim effect."
				},
				"position": {
					"type": "string",
					"enum": ["center", "top", "bottom"],
					"default": "center"
				},
				"font": {
					"type": "string",
					"default": "JetBrainsMono"
				}
			}
		}
	}
}
```

### 3.2 Renderer Interface Contract

Every renderer implements the same logical interface:

```
render(scene: dict, index: int, build_dir: str) -> str
```

- `scene`: A single scene object from the scene graph's `scenes` array
- `index`: Zero-based scene index (used for output filename)
- `build_dir`: Path to `build/` directory
- Returns: Absolute path to the rendered clip file

**Output requirements for all renderers:**

- Format: MP4 (H.264 video, no audio)
- Resolution: **900x1200**
- Framerate: 30fps
- Pixel format: yuv420p
- No audio track in clip files (audio is mixed during assembly)
- Content fills the frame — no empty black borders unless required by the scene type (e.g., diagram padding)

### 3.3 Audio Interface Contract

```
synthesize(text: str, output_path: str, scene_type: str) -> int
```

- `text`: Narration text
- `output_path`: Where to write the WAV file
- `scene_type`: Scene type string — if `terminal`, `diagram`, or `browser`, also write word-level timing to `build/audio/{index}.json`
- Returns: Audio duration in milliseconds

**Output requirements:**

- Format: WAV
- Sample rate: 22050 Hz (piper default)
- Channels: mono

### 3.4 Assembly Interface Contract

```
assemble(scene_graph_path: str, build_dir: str, background_path: str) -> str
```

- `scene_graph_path`: Path to validated scene graph JSON
- `build_dir`: Path to `build/` directory (contains `clips/` and `audio/`)
- `background_path`: Absolute path to selected background video from registry
- Returns: Absolute path to final video

**Output requirements:**

- Format: MP4 (H.264 video, AAC audio)
- Resolution: 1080x1920 (900x1200 clips composited at center, background fills canvas)
- Framerate: 30fps
- `build/output/captions.srt`: SRT file covering terminal/diagram/browser scenes only, with timestamps offset to absolute video position

---

## 4. External Dependencies

| Tool             | Purpose                               | Install                                                                                  |
| ---------------- | ------------------------------------- | ---------------------------------------------------------------------------------------- |
| `ffmpeg`         | Video/audio processing, assembly      | `apt install ffmpeg` or `brew install ffmpeg`                                            |
| `vhs`            | Terminal session recording            | `go install github.com/charmbracelet/vhs@latest`                                         |
| `piper`          | Text-to-speech                        | GitHub releases — binary + `.onnx` voice model. Set `PIPER_MODEL=/path/to/model.onnx`    |
| `stable-whisper` | Word-level forced alignment for SRT   | `pip install stable-whisper` — requires piper WAV + original transcript text             |
| `mermaid-cli`    | Mermaid diagram rendering             | `npm install -g @mermaid-js/mermaid-cli`                                                 |
| `playwright`     | HTML to image (browser renderer)      | `pip install playwright && playwright install chromium`                                  |
| `jq`             | JSON processing (optional, debugging) | `apt install jq`                                                                         |
| `ollama`         | Local LLM for Brain layer             | `curl -fsSL https://ollama.com/install.sh \| sh` — set `OLLAMA_MODEL=llama3:8b-instruct` |
| Python 3.10+     | Orchestration, module runtime         | System or `pyenv`                                                                        |
| `jsonschema`     | Python JSON schema validation         | `pip install jsonschema`                                                                 |

---

## 5. Example Scene Graph Instance

```json
{
	"meta": {
		"title": "What happens when you type google.com",
		"resolution": { "width": 1080, "height": 1920 },
		"fps": 30
	},
	"scenes": [
		{
			"type": "text_overlay",
			"duration_ms": 3000,
			"narration": "What really happens when you type google.com and press Enter?",
			"content": {
				"text": "What happens when you\ntype google.com?",
				"font_size": 72,
				"color": "#ffffff",
				"bg_color": "#1a1a2e",
				"position": "center"
			}
		},
		{
			"type": "terminal",
			"duration_ms": 5000,
			"narration": "First, your browser needs to find the IP address of google.com. It does this through a DNS lookup.",
			"content": {
				"commands": [
					{
						"input": "nslookup google.com",
						"output": "Server:  8.8.8.8\nAddress: 8.8.8.8#53\n\nNon-authoritative answer:\nName: google.com\nAddress: 142.250.80.46",
						"delay_ms": 800
					}
				],
				"prompt": "$ ",
				"theme": "dark"
			}
		},
		{
			"type": "diagram",
			"duration_ms": 6000,
			"narration": "The DNS resolution involves multiple servers. Your request goes from the local resolver to the root server, then the TLD server, and finally the authoritative server.",
			"content": {
				"diagram_format": "mermaid",
				"diagram_source": "graph LR\n  Browser --> Resolver --> Root --> TLD --> Auth\n  Auth -->|142.250.80.46| Resolver",
				"bg_color": "#1a1a2e"
			}
		},
		{
			"type": "terminal",
			"duration_ms": 5000,
			"narration": "Next, your browser establishes a TCP connection with the server using a three-way handshake.",
			"content": {
				"commands": [
					{
						"input": "curl -v https://google.com 2>&1 | head -20",
						"output": "* Trying 142.250.80.46:443...\n* Connected to google.com (142.250.80.46) port 443\n* SSL connection using TLS 1.3\n> GET / HTTP/2\n> Host: google.com\n> User-Agent: curl/8.1.2\n> Accept: */*\n>\n< HTTP/2 301\n< location: https://www.google.com/",
						"delay_ms": 600
					}
				],
				"prompt": "$ ",
				"theme": "dark"
			}
		},
		{
			"type": "browser",
			"duration_ms": 4000,
			"narration": "Finally, the server responds with the HTML page, and your browser renders it on screen.",
			"content": {
				"url": "https://www.google.com",
				"page_html": "<div style='text-align:center; padding-top:200px;'><h1 style='font-size:64px; color:#4285f4;'>Google</h1><input style='width:400px; padding:12px; border-radius:24px; border:1px solid #ddd;' placeholder='Search Google or type a URL'></div>"
			}
		},
		{
			"type": "text_overlay",
			"duration_ms": 3000,
			"narration": "And that's what happens behind the scenes every time you visit a website.",
			"content": {
				"text": "All of this happens\nin milliseconds.",
				"font_size": 64,
				"color": "#00ff88",
				"bg_color": "#1a1a2e",
				"position": "center"
			}
		}
	]
}
```
