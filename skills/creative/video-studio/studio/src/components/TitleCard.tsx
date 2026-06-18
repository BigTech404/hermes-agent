import React from 'react';
import {
  AbsoluteFill,
  interpolate,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import type {TitleCard as TitleCardSpec} from '../schema';

// A title / lower-third with a spring entrance and eased exit. Spring (damped,
// no overshoot) gives the confident, weighted motion of a pro lower-third
// instead of a linear pop-in.
export const TitleCard: React.FC<{spec: TitleCardSpec}> = ({spec}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const hold = spec.durationInFrames ?? 90;

  const enter = spring({frame, fps, config: {damping: 200}, durationInFrames: 18});
  const exit = interpolate(frame, [hold - 12, hold], [1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const opacity = Math.min(enter, exit);
  if (opacity <= 0 && frame > hold) return null;

  const lowerThird = spec.position === 'lower-third';
  const translateY = interpolate(enter, [0, 1], [lowerThird ? 28 : 18, 0]);

  return (
    <AbsoluteFill
      style={{
        justifyContent: lowerThird ? 'flex-end' : 'center',
        alignItems: lowerThird ? 'flex-start' : 'center',
        padding: lowerThird ? '0 0 12% 8%' : 0,
      }}
    >
      <div
        style={{
          opacity,
          transform: `translateY(${translateY}px)`,
          textAlign: lowerThird ? 'left' : 'center',
          fontFamily:
            '-apple-system, "SF Pro Display", "Inter", "Helvetica Neue", Arial, sans-serif',
          color: '#ffffff',
          textShadow: '0 4px 24px rgba(0,0,0,0.55)',
          maxWidth: '84%',
        }}
      >
        <div style={{fontSize: lowerThird ? 64 : 92, fontWeight: 800, lineHeight: 1.05}}>
          {spec.text}
        </div>
        {spec.subtitle ? (
          <div
            style={{
              marginTop: 14,
              fontSize: lowerThird ? 34 : 44,
              fontWeight: 500,
              opacity: 0.92,
            }}
          >
            {spec.subtitle}
          </div>
        ) : null}
      </div>
    </AbsoluteFill>
  );
};
