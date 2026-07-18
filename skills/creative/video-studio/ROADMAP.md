# Video Studio — Roadmap (pointer)

The full, living quality & "one-shot" roadmap lives in the Obsidian Vault:

**`~/Documents/Obsidian Vault/projects/VideoStudio/video-studio-roadmap.md`**

It's kept in the vault (not this repo) because it's a strategy doc that evolves and
links to other vision notes, and because this repo is a NousResearch fork due for an
upstream re-sync — the roadmap shouldn't add to that rebase surface.

## Summary

**Goal:** an agent takes a video idea off the Task Engine and returns a stunning, smooth,
engaging video needing little/no revision. Ingredients: Grok Imagine (stills/clips) +
Remotion (edit) + ElevenLabs (VO) + whisper (captions) + a "Director" brain.

**Why current output is clunky:** we built a slideshow-with-motion; "stunning Remotion" is
motion graphics. Plus fixable defects — no motion blur, Grok(24fps)→comp(30fps) judder,
720p upscale shimmer, timid uniform easing, no graphics layer.

**Phases:**
1. **Smoothness fundamentals** *(kills "choppy")* — motion blur, 60fps, retuned Ken Burns,
   resolution-aware sizing, Real-ESRGAN/RIFE.
2. **Motion graphics** *(kills "lackluster")* — scene-template library, kinetic typography /
   karaoke captions, brand kit.
3. **Missing ingredients** — music selection/generation, SFX.
4. **The Director** — planning skill, prompt builders + style bible, self-critique loop,
   Task Engine integration → one-shot.

**Shipped:** real music ducking (`0c47c2bbb`), auto-captions (`fae64c842`).
