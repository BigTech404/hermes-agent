import React from 'react';
import {AbsoluteFill, Audio, interpolate} from 'remotion';
import {
  linearTiming,
  springTiming,
  TransitionSeries,
  type TransitionPresentation,
} from '@remotion/transitions';
import {fade} from '@remotion/transitions/fade';
import {slide} from '@remotion/transitions/slide';
import {wipe} from '@remotion/transitions/wipe';
import {flip} from '@remotion/transitions/flip';
import {clockWipe} from '@remotion/transitions/clock-wipe';
import type {EditSpec, Transition} from './schema';
import {Shot} from './components/Shot';
import {resolveSrc} from './lib/resolveSrc';

// Map an edit-spec transition onto a @remotion/transitions presentation +
// timing. Fades/wipes get linear timing (even, filmic); slides/flips get a
// damped spring (weighted, no overshoot) — the difference between a cut that
// feels designed and one that feels mechanical.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const presentationFor = (
  t: Transition,
  width: number,
  height: number,
): TransitionPresentation<any> => {
  switch (t.type) {
    case 'slide':
      return slide({direction: t.direction});
    case 'wipe':
      return wipe({direction: t.direction});
    case 'flip':
      return flip({direction: t.direction === 'from-right' ? 'from-right' : 'from-left'});
    case 'clockWipe':
      return clockWipe({width, height});
    case 'dipToBlack':
    case 'fade':
    default:
      return fade();
  }
};

const timingFor = (t: Transition) => {
  if (t.type === 'slide' || t.type === 'flip') {
    return springTiming({config: {damping: 200}, durationInFrames: t.durationInFrames});
  }
  return linearTiming({durationInFrames: t.durationInFrames});
};

// Music volume: a static level, or — when the tool supplied a duck curve —
// a per-frame function that interpolates the automation so the bed ramps down
// under speech and swells back in the gaps (smooth attack/release, no stepping).
const musicVolumeFn = (spec: EditSpec): number | ((f: number) => number) => {
  const kf = spec.musicVolumeKeyframes;
  if (!kf || kf.length === 0) return spec.musicVolume;
  if (kf.length === 1) return kf[0].volume;
  const frames = kf.map((k) => k.frame);
  const vols = kf.map((k) => k.volume);
  return (f: number) =>
    interpolate(f, frames, vols, {
      extrapolateLeft: 'clamp',
      extrapolateRight: 'clamp',
    });
};

export const Edit: React.FC<EditSpec> = (spec) => {
  const {shots, width, height, fps, background, captionStyle} = spec;

  const children: React.ReactNode[] = [];
  shots.forEach((shot, i) => {
    const t = shot.transition;
    if (i > 0 && t && t.type !== 'none') {
      children.push(
        <TransitionSeries.Transition
          key={`t-${i}`}
          presentation={presentationFor(t, width, height)}
          timing={timingFor(t)}
        />,
      );
    }
    children.push(
      <TransitionSeries.Sequence key={`s-${i}`} durationInFrames={shot.durationInFrames}>
        <Shot shot={shot} captionStyle={captionStyle} fps={fps} />
      </TransitionSeries.Sequence>,
    );
  });

  return (
    <AbsoluteFill style={{backgroundColor: background}}>
      <TransitionSeries>{children}</TransitionSeries>
      {spec.audio ? <Audio src={resolveSrc(spec.audio)} volume={spec.audioVolume} /> : null}
      {spec.music ? (
        <Audio src={resolveSrc(spec.music)} volume={musicVolumeFn(spec)} />
      ) : null}
    </AbsoluteFill>
  );
};
