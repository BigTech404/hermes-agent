import {z} from 'zod';

// ---------------------------------------------------------------------------
// The edit spec — the single JSON contract the `video_compose` tool writes and
// this composition renders. Everything is frame-based (not seconds) so timing
// is exact; the tool converts seconds→frames using the spec fps before writing.
// ---------------------------------------------------------------------------

export const easingName = z.enum(['linear', 'easeIn', 'easeOut', 'easeInOut']);

// Ken Burns: a slow, sub-pixel-smooth push/pan. zoom is a scale multiplier,
// pan is expressed in PERCENT of the frame so it is resolution-independent.
// This is what replaces choppy ffmpeg `zoompan` — interpolation is continuous,
// eased, and rendered at the composition fps, so there is no stair-stepping.
export const motion = z.object({
  zoomFrom: z.number().default(1),
  zoomTo: z.number().default(1.08),
  panFromX: z.number().default(0),
  panFromY: z.number().default(0),
  panToX: z.number().default(0),
  panToY: z.number().default(0),
  easing: easingName.default('easeInOut'),
});

// A transition INTO a shot (ignored on the first shot). Presets map to
// @remotion/transitions, which composite with real spring/linear timing — far
// smoother and more varied than ffmpeg xfade.
export const transition = z.object({
  type: z
    .enum(['none', 'fade', 'slide', 'wipe', 'flip', 'clockWipe', 'dipToBlack'])
    .default('fade'),
  durationInFrames: z.number().int().positive().default(18),
  direction: z
    .enum(['from-left', 'from-right', 'from-top', 'from-bottom'])
    .default('from-left'),
});

export const caption = z.object({
  text: z.string(),
  // Frame window RELATIVE to the shot's start.
  from: z.number().int().nonnegative().default(0),
  to: z.number().int().positive(),
});

export const titleCard = z.object({
  text: z.string(),
  subtitle: z.string().optional(),
  // How long the title holds (frames, relative to shot start). Defaults handled
  // in the component.
  durationInFrames: z.number().int().positive().optional(),
  position: z.enum(['center', 'lower-third']).default('center'),
});

export const shot = z.object({
  src: z.string(), // absolute path or URL to a clip or still
  type: z.enum(['video', 'image']).default('video'),
  durationInFrames: z.number().int().positive().default(120),
  // For video shots: where to start reading the source clip (frames).
  trimStartInFrames: z.number().int().nonnegative().default(0),
  motion: motion.optional(),
  transition: transition.optional(),
  captions: z.array(caption).default([]),
  title: titleCard.optional(),
  volume: z.number().min(0).max(1).default(1),
});

export const captionStyle = z.object({
  fontFamily: z
    .string()
    .default(
      '-apple-system, "SF Pro Display", "Inter", "Helvetica Neue", Arial, sans-serif',
    ),
  fontSize: z.number().default(54),
  color: z.string().default('#ffffff'),
  strokeColor: z.string().default('rgba(0,0,0,0.85)'),
  position: z.enum(['bottom', 'center', 'top']).default('bottom'),
});

export const editSpec = z.object({
  fps: z.number().int().positive().default(30),
  width: z.number().int().positive().default(1920),
  height: z.number().int().positive().default(1080),
  background: z.string().default('#000000'),
  // Optional full-length narration/music bed laid over the whole edit.
  audio: z.string().optional(),
  audioVolume: z.number().min(0).max(1).default(1),
  // Optional separate music bed. `musicVolume` is the music's full level (in
  // gaps / when nobody is speaking). When narration is present, the tool
  // analyses the voice track and supplies `musicVolumeKeyframes` — a volume
  // automation curve that ducks the bed down under speech and lets it swell
  // back up in the gaps. Real sidechain-style ducking, not a flat level.
  music: z.string().optional(),
  musicVolume: z.number().min(0).max(1).default(0.18),
  // Per-frame music volume automation (sorted, strictly increasing frames).
  // When present it overrides `musicVolume`; the renderer interpolates between
  // points so the duck has smooth attack/release instead of stepping.
  musicVolumeKeyframes: z
    .array(
      z.object({
        frame: z.number().int().nonnegative(),
        volume: z.number().min(0).max(1),
      }),
    )
    .optional(),
  shots: z.array(shot).min(1),
  captionStyle: captionStyle.default({}),
});

export type EditSpec = z.infer<typeof editSpec>;
export type Shot = z.infer<typeof shot>;
export type Motion = z.infer<typeof motion>;
export type Transition = z.infer<typeof transition>;
export type Caption = z.infer<typeof caption>;
export type TitleCard = z.infer<typeof titleCard>;
export type CaptionStyle = z.infer<typeof captionStyle>;

// Composition duration with a TransitionSeries = sum of shot durations minus
// the overlap consumed by each (non-first, non-none) transition.
export const computeDurationInFrames = (spec: EditSpec): number => {
  let total = 0;
  spec.shots.forEach((s, i) => {
    total += s.durationInFrames;
    if (i > 0 && s.transition && s.transition.type !== 'none') {
      total -= Math.min(
        s.transition.durationInFrames,
        s.durationInFrames - 1,
        spec.shots[i - 1].durationInFrames - 1,
      );
    }
  });
  return Math.max(1, Math.round(total));
};
