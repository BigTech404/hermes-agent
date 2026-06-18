import React from 'react';
import {AbsoluteFill, Easing, interpolate, useCurrentFrame} from 'remotion';
import type {Motion} from '../schema';

const EASINGS: Record<NonNullable<Motion['easing']>, (n: number) => number> = {
  linear: (n) => n,
  easeIn: Easing.in(Easing.cubic),
  easeOut: Easing.out(Easing.cubic),
  easeInOut: Easing.inOut(Easing.cubic),
};

// Smooth, eased Ken Burns. The transform is continuous and sub-pixel, so motion
// reads as a slow cinematic push/pan — no integer stair-stepping. A tiny
// `scale` floor (>1) avoids exposing the frame edge while panning.
export const KenBurns: React.FC<{
  motion?: Motion;
  durationInFrames: number;
  children: React.ReactNode;
}> = ({motion, durationInFrames, children}) => {
  const frame = useCurrentFrame();

  if (!motion) {
    return <AbsoluteFill>{children}</AbsoluteFill>;
  }

  const ease = EASINGS[motion.easing] ?? EASINGS.easeInOut;
  const range = [0, Math.max(1, durationInFrames - 1)];
  const opts = {easing: ease, extrapolateLeft: 'clamp', extrapolateRight: 'clamp'} as const;

  const scale = interpolate(frame, range, [motion.zoomFrom, motion.zoomTo], opts);
  const x = interpolate(frame, range, [motion.panFromX, motion.panToX], opts);
  const y = interpolate(frame, range, [motion.panFromY, motion.panToY], opts);

  return (
    <AbsoluteFill style={{overflow: 'hidden'}}>
      <AbsoluteFill
        style={{
          transform: `scale(${scale}) translate(${x}%, ${y}%)`,
          transformOrigin: 'center center',
          // Hint the compositor to render the transform on its own layer for
          // crisp sub-pixel sampling.
          willChange: 'transform',
        }}
      >
        {children}
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
