import React from 'react';
import {AbsoluteFill, Img, OffthreadVideo} from 'remotion';
import type {CaptionStyle, Shot as ShotSpec} from '../schema';
import {Captions} from './Captions';
import {KenBurns} from './KenBurns';
import {TitleCard} from './TitleCard';
import {resolveSrc} from '../lib/resolveSrc';

// One shot: the footage (video or still), an eased Ken Burns layer, then
// burned captions and an optional title on top. Everything is sized to fill
// the frame and centre-cropped via objectFit:'cover' so mixed aspect ratios
// never letterbox mid-edit.
export const Shot: React.FC<{
  shot: ShotSpec;
  captionStyle: CaptionStyle;
  fps: number;
}> = ({shot, captionStyle}) => {
  const media =
    shot.type === 'image' ? (
      <Img src={resolveSrc(shot.src)} style={{width: '100%', height: '100%', objectFit: 'cover'}} />
    ) : (
      <OffthreadVideo
        src={resolveSrc(shot.src)}
        trimBefore={shot.trimStartInFrames || undefined}
        volume={shot.volume}
        style={{width: '100%', height: '100%', objectFit: 'cover'}}
      />
    );

  return (
    <AbsoluteFill>
      <KenBurns motion={shot.motion} durationInFrames={shot.durationInFrames}>
        {media}
      </KenBurns>
      {shot.captions && shot.captions.length > 0 ? (
        <Captions captions={shot.captions} style={captionStyle} />
      ) : null}
      {shot.title ? <TitleCard spec={shot.title} /> : null}
    </AbsoluteFill>
  );
};
