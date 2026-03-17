# Video Generation Pipeline - Execution Checklist

## Phase 1: Foundation (MVP - Single Hardcoded Video)

Goal: Produce one complete video from a hand-written scene graph. No Brain layer yet.

- [x] Set up project directory structure per `architecture.md` (including `.cache/clips/`)
- [ ] Install core dependencies: `ffmpeg`, `vhs`, `piper-tts`, `jq`
- [ ] Install diagram tooling: `mermaid-cli` (`npm install -g @mermaid-js/mermaid-cli`)
- [ ] Install browser renderer: `pip install playwright && playwright install chromium`
- [ ] Install word-level forced alignment for SRT: `pip install stable-whisper`
- [ ] Add at least one background video to `./backgrounds/` (pre-normalized: 1080x1920, H.264, 30fps)
- [x] Write the Scene Graph JSON schema (`schemas/scene_graph.schema.json`)
- [x] Write a sample scene graph by hand for "What happens when you type google.com" (`examples/google_dns.json`)
- [x] Write schema validation script (`src/validate.py` — two-pass: JSON Schema + template ID cross-check)
- [ ] Validate the sample scene graph passes schema validation

### Terminal Renderer

- [x] Write the terminal renderer module (`src/renderers/terminal.py`)
- [x] Input: scene object with `commands` array -> Output: `.tape` file for VHS
- [x] Generate VHS tape from scene content with these fixed settings in every tape:
  - `Set Width 75` (starting point for ~900px at FontSize 20 — calibrate with ffprobe on first test run)
  - `Set Height 40` (rows — calibrate to fit 1200px)
  - `Set FontSize 20`
  - `Set Margin 0` (eliminates outer shadow zone; required for clean ffmpeg crop)
  - `Set BorderRadius 0` (rectangular terminal; rounded corners produce composited shadows)
  - `Set Padding 4`
  - `Env PAGER cat` / `Env GIT_PAGER cat` / `Env MANPAGER cat` — **must be in every tape** or any command that triggers a pager will hang the pipeline forever
- [x] Run VHS to produce raw clip — **do not attempt to pre-time the animation to match audio duration here**; VHS renders at its natural duration driven by `delay_ms` values. Duration matching (freeze-frame extend or speed-up) is handled entirely by assembly.
- [x] Post-process with ffmpeg: crop/scale to 900x1200, no padding, content fills the frame, 30fps
- [ ] Test: render one terminal scene, verify output is valid MP4 at 900x1200

### Text Overlay Renderer

- [x] Write the text overlay renderer module (`src/renderers/text_overlay.py`)
- [x] Input: scene object with `text`, `font_size`, `position` -> Output: MP4 clip at 900x1200
- [x] **Escape all text before passing to `ffmpeg drawtext`**: `\` → `\\`, `:` → `\:`, `'` → `'\''`, `%` → `%%`
- [x] Use ffmpeg `drawtext` or `lavfi` color source + text filter
- [x] Ensure minimum font size of 56px so text is readable at phone screen size
- [ ] Test: render one text overlay scene with colons and backslashes in text, verify output at 900x1200

### Diagram Renderer

- [x] Write the diagram renderer module (`src/renderers/diagram.py`)
- [x] Input: scene object with `diagram_source` (Mermaid syntax only) -> Output: MP4 clip at 900x1200
- [x] Render diagram to PNG via `mmdc` (Mermaid CLI)
- [x] Scale PNG to fit within 900x1200 with ffmpeg (pad with bg color, do not stretch)
- [ ] Test: render one diagram scene, verify output at 900x1200

### Browser Renderer

- [x] Write the browser renderer module (`src/renderers/browser.py`)
- [x] Create HTML template for browser chrome (address bar, tabs, content area) sized 900px wide (`templates/browser_chrome.html`)
- [x] Input: scene object with `url`, `page_content` -> Output: MP4 clip at 900x1200
- [x] Inject scene content into HTML template
- [x] Screenshot HTML with Playwright (headless Chromium) at 900x1200 — no Xvfb required
- [x] Convert screenshot to video clip with ffmpeg
- [ ] Test: render one browser scene, verify output at 900x1200

### Audio Layer

- [ ] Download and configure a `piper-tts` voice model (en_US, medium quality) — pin this model, never change it
- [ ] Set `PIPER_MODEL=/path/to/model.onnx` in project config (e.g. `.env`) — audio.py reads this env var
- [x] Write the TTS module (`src/audio.py`)
- [x] Input: narration text -> Output:
  - `build/audio/{index}.wav` via piper (step 1)
  - `build/audio/{index}.json` (word-level timing) via `stable-whisper` forced alignment on the WAV + original narration text (step 2). Do NOT call stable-whisper for `text_overlay` scenes — only `terminal`, `diagram`, `browser`.
- [ ] Test: generate speech for one scene's narration, verify WAV is non-empty and duration is returned

### Assembly Layer

- [x] Write assembly module (`src/assembly.py`)
- [x] Implement background video selection: pick randomly from `./backgrounds/`, loop if shorter than total duration
- [x] Reconcile scene durations with audio durations per scene:
  - If clip is **shorter** than audio: freeze-frame extend the last frame (`ffmpeg -vf tpad=stop_mode=clone:stop_duration=<N>`) — terminal holds on final state, diagram/browser hold still
  - If clip is **longer** than audio: speed up the clip (`ffmpeg -vf setpts=PTS*(audio_dur/clip_dur)`) — log a warning if speedup ratio > 1.5x
  - Audio is never sped up or altered — speech quality is non-negotiable
- [x] For each scene: composite 900x1200 clip centered on 1080x1920 background video frame
- [x] Optionally add a semi-transparent dark scrim (e.g., rgba(0,0,0,0.45)) behind the render rectangle for contrast
- [x] Create ffmpeg concat/filter plan for all composited scenes in order
- [x] Mix audio track across all scenes sequentially
- [x] Generate `build/output/captions.srt` — SRT entries for `terminal`, `diagram`, and `browser` scenes only, with timestamps offset to absolute video position. `text_overlay` scenes are skipped (YouTube auto-captions handle plain narration reliably; user disables auto-captions during technical segments).
- [x] Output: 1080x1920, H.264, AAC audio, 30fps
- [ ] Test: assemble the sample scene graph into a final video
- [ ] Verify final video plays correctly in VLC/mpv

### Orchestrator

- [x] Write `pipeline.py` orchestrator
- [x] Implement lock file acquisition on startup (`fcntl.flock` on `/tmp/pipeline.lock`) — exit immediately if already locked. Release on exit via `try/finally`.
- [x] Implement build directory creation/cleaning (`build/` only — `.cache/clips/` is never cleaned)
- [x] Wire up execution order: validate -> **word-count pre-check** -> **TTS (all scenes)** -> render (all scenes, using audio durations) -> assemble
- [x] Word-count pre-check: after Brain/validation, sum all `narration` word counts — log `WARNING: ~Xs estimated speech, quality gate may fail` if total exceeds 120 words. Do not halt — just warn, then continue.
- [x] Add dependency checks (exit fast if `ffmpeg`/`vhs`/`piper`/`mmdc` not found)
- [x] Add `--background <path>` flag to override random selection
- [ ] Run full pipeline on the sample scene graph end-to-end
- [ ] Verify reproducibility: run twice with same `--background`, compare output (should be identical)

---

## Phase 2: Brain Layer (Script-to-Scene-Graph Automation)

Goal: Accept a plain-text script and automatically produce a valid scene graph.

- [ ] Install `ollama` and pull a model — set `OLLAMA_MODEL=llama3:8b-instruct` (or equivalent 8B+ instruct model) in project config. Document the minimum model requirement.
- [ ] Write the Brain module
- [ ] Craft system prompt per `ai-context/brain_prompt_template.md`:
  - Schema embedded at runtime from `schemas/scene_graph.schema.json`
  - Word-count constraint: **90–120 total narration words** (piper ≈ 140 wpm; 120 words ≈ 51s). LLM must count words before outputting
  - Mandatory structure: text_overlay intro + at least 1 terminal/diagram scene + text_overlay outro
  - Style: technical audience, no basic definitions, direct language
- [ ] For `--auto` mode with no queued topic: use the auto-topic prompt from `brain_prompt_template.md` which instructs the LLM to pick a random tech topic from a curated list
- [ ] Write 2-3 few-shot examples (input script -> expected scene graph)
- [ ] Implement LLM call via `ollama` HTTP API with `"format": "json"` to enforce syntactically valid JSON output
- [ ] Parse and validate LLM output against scene graph schema
- [ ] On validation failure, re-prompt with the error message appended — retry up to **3 times total**
- [ ] If all retries fail, exit with last error and preserve raw output at `build/brain_raw_output.json`
- [ ] Test: run Brain on 3 different scripts, verify all produce valid scene graphs (including some that would fail on first attempt with a weaker model)
- [ ] Integrate Brain into orchestrator as the first pipeline stage
- [ ] Test full pipeline: script.txt -> final.mp4

---

## Phase 3: Robustness and Quality

Goal: Handle edge cases, improve output quality, add caching.

- [ ] Add duration reconciliation logic (extend scene if audio is longer, pad silence if shorter)
- [ ] Add input validation (reject scripts under 10 chars, over 2000 words)
- [ ] Add per-renderer dependency checks with actionable install instructions
- [ ] Add clip format verification before assembly (all clips must be 900x1200, same codec, 30fps)
- [ ] Add background format verification (must be 1080x1920, H.264, 30fps — reject and log if not)
- [ ] Implement content-based caching: `sha256` of scene content -> `.cache/clips/<hash>.mp4`. Cache lives outside `build/` so it survives cleaning. Include `RENDERER_VERSION` in hash key.
- [ ] Add `--skip-brain` flag to orchestrator (use existing scene graph, skip LLM)
- [ ] Add `--scene N` flag: re-render only scene N, skip clean step, re-run assembly with existing clips for all other scenes
- [ ] Add quality gate:
  - [ ] Output duration: 30s–59s
  - [ ] Resolution exactly 1080x1920 (via `ffprobe`)
  - [ ] Audio non-silent: mean volume > -30 dBFS (via `ffmpeg volumedetect`)
  - [ ] File size > 1MB
  - [ ] Scene count ≥ 3
- [ ] Test with 5+ different scripts covering all scene types
- [ ] Fix any rendering edge cases discovered during testing

---

## Phase 4: Templates and Reuse

Goal: Build a library of reusable components to reduce LLM dependence.

- [ ] Create template scene graph fragments for common patterns:
  - [ ] DNS resolution terminal scene
  - [ ] TCP handshake diagram
  - [ ] HTTP request/response terminal scene
  - [ ] Browser loading page simulation
  - [ ] Title card / intro text overlay
  - [ ] Closing card text overlay
- [ ] Create a template registry (`templates/registry.json`) mapping pattern names to fragments
- [ ] **Update validator (`validate.py`) to check all template IDs referenced in a scene graph against `templates/registry.json`** — fail validation if any referenced ID doesn't exist
- [ ] Update Brain layer to reference templates by ID instead of generating full scene content
- [ ] Test: verify template-based scenes render identically every time

---

## Phase 5: Daily Production Infrastructure

Goal: Make daily output sustainable with minimal manual effort.

- [ ] Create `queue/topics.txt` — one topic per line, Brain pops from top
- [ ] Create `queue/done.txt` — completed topics appended with timestamp
- [ ] Add `--auto` mode to orchestrator: pop topic, generate, quality-gate, archive to `done/YYYY-MM-DD/`
- [ ] Brain outputs the following to the scene graph `meta` block; orchestrator extracts to `build/metadata.json`:
  - [ ] `youtube_title` (max 60 chars)
  - [ ] `youtube_description` (2-3 sentences + hashtags)
  - [ ] `youtube_tags` (array)
  - [ ] `background_mood` (`dark_tech`, `neutral`, or `energetic`) — orchestrator uses this to filter background pool
- [ ] Add thumbnail generation: extract best frame from scene graph, write to `build/thumbnail.png`
- [ ] Add pipeline logging: timestamps, stage durations, errors -> `logs/pipeline.log`
- [ ] Add `--dry-run` flag: Brain + validation only, no rendering
- [ ] Parallelize TTS and rendering phases independently using Python `multiprocessing` (TTS phase runs first and fully completes before render phase starts)
- [ ] Confirm `backgrounds/registry.json` exists and matches schema in `architecture.md` (mood tags + rotation fields already defined; add new background entries here as files are added)
- [ ] Orchestrator filters registry by `background_mood`, picks entry with lowest `used_count`, updates `used_count` and `last_used` after a successful run. Track which background was used in `build/metadata.json`.
- [ ] Write a Makefile as the top-level entry point (`make video`, `make auto`, `make dry-run`)
- [ ] Set up cron — **must hardcode PATH** so VHS can find ffmpeg (cron's default PATH is `/usr/bin:/bin` and will miss `/usr/local/bin`):
  ```
  0 8 * * * PATH=/usr/local/bin:/usr/bin:/bin make -C /absolute/path/to/project auto >> /absolute/path/to/logs/cron.log 2>&1
  ```
- [ ] Run 5 consecutive daily runs unattended, verify all pass quality gate
- [ ] Document setup and usage in README
