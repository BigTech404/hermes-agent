import React from 'react';
import {AbsoluteFill, interpolate, useCurrentFrame} from 'remotion';
import type {Caption, CaptionStyle} from '../schema';

const FADE = 8; // frames of fade in/out per caption — soft, never a hard cut

// AbsoluteFill is a column flexbox: justifyContent is the VERTICAL axis,
// alignItems the horizontal. Captions are always horizontally centred; position
// just moves them up/down.
const positionStyle = (pos: CaptionStyle['position']): React.CSSProperties => {
  if (pos === 'top') return {justifyContent: 'flex-start', paddingTop: '8%'};
  if (pos === 'center') return {justifyContent: 'center'};
  return {justifyContent: 'flex-end', paddingBottom: '9%'};
};

// Burned-in captions, faded per window. Heavy text-shadow stroke keeps them
// legible over any footage without a distracting box.
export const Captions: React.FC<{
  captions: Caption[];
  style: CaptionStyle;
}> = ({captions, style}) => {
  const frame = useCurrentFrame();

  return (
    <AbsoluteFill style={{alignItems: 'center', ...positionStyle(style.position)}}>
      {captions.map((c, i) => {
        if (frame < c.from || frame > c.to) return null;
        const opacity = interpolate(
          frame,
          [c.from, c.from + FADE, c.to - FADE, c.to],
          [0, 1, 1, 0],
          {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'},
        );
        return (
          <div
            key={i}
            style={{
              opacity,
              maxWidth: '82%',
              textAlign: 'center',
              fontFamily: style.fontFamily,
              fontSize: style.fontSize,
              fontWeight: 700,
              lineHeight: 1.2,
              color: style.color,
              textShadow: `0 2px 12px ${style.strokeColor}, 0 0 2px ${style.strokeColor}`,
              padding: '0 4%',
            }}
          >
            {c.text}
          </div>
        );
      })}
    </AbsoluteFill>
  );
};
