import React from 'react';
import {Composition} from 'remotion';
import {Edit} from './Edit';
import {computeDurationInFrames, editSpec, type EditSpec} from './schema';

// A demo spec so `remotion studio` opens with something playing and the tool
// layer has a known-good shape to diff against. Real renders pass --props.
const demo: EditSpec = editSpec.parse({
  fps: 30,
  width: 1920,
  height: 1080,
  shots: [
    {
      src: 'https://upload.wikimedia.org/wikipedia/commons/thumb/3/3a/Cat03.jpg/1200px-Cat03.jpg',
      type: 'image',
      durationInFrames: 90,
      motion: {zoomFrom: 1.0, zoomTo: 1.12, panToX: -3, easing: 'easeInOut'},
      title: {text: 'Video Studio', subtitle: 'smooth by default', position: 'center'},
    },
    {
      src: 'https://upload.wikimedia.org/wikipedia/commons/thumb/3/3a/Cat03.jpg/1200px-Cat03.jpg',
      type: 'image',
      durationInFrames: 90,
      motion: {zoomFrom: 1.12, zoomTo: 1.0, panFromX: -3, easing: 'easeInOut'},
      transition: {type: 'slide', durationInFrames: 20, direction: 'from-right'},
      captions: [{text: 'Eased Ken Burns, designed transitions.', from: 6, to: 84}],
    },
  ],
});

export const RemotionRoot: React.FC = () => {
  return (
    <Composition
      id="Edit"
      component={Edit}
      schema={editSpec}
      defaultProps={demo}
      fps={demo.fps}
      width={demo.width}
      height={demo.height}
      durationInFrames={computeDurationInFrames(demo)}
      // Re-derive size + duration from whatever --props the tool passes, so the
      // CLI never needs --width/--height/--duration flags.
      calculateMetadata={({props}) => {
        // Parse through the schema so every zod default (captions:[], easing,
        // volume, …) is materialised, then hand the PARSED props back to the
        // component — otherwise it receives the raw input and trips over
        // omitted optional fields.
        const parsed = editSpec.parse(props);
        return {
          props: parsed,
          fps: parsed.fps,
          width: parsed.width,
          height: parsed.height,
          durationInFrames: computeDurationInFrames(parsed),
        };
      }}
    />
  );
};
