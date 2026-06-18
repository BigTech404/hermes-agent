// Remotion CLI render config. Quality-leaning defaults so the rendered file
// looks like an editor cut, not a screen capture: high-quality H.264, full
// colour range, and overwrite so re-renders are idempotent for the tool layer.
import {Config} from '@remotion/cli/config';

Config.setVideoImageFormat('jpeg');
Config.setOverwriteOutput(true);
// CRF 18 ≈ visually lossless H.264; the studio output is a master that the
// skill can downscale/upscale per-platform afterwards.
Config.setCodec('h264');
Config.setCrf(18);
// Concurrency left to Remotion's default (scales to cores); cap if a long job
// starves the box by setting RENDER_CONCURRENCY in the tool layer instead.
