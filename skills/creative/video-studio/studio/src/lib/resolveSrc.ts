import {staticFile} from 'remotion';

// Chromium blocks file:// and absolute local paths in the renderer, so local
// assets are staged into a per-job public dir by the `video_compose` tool and
// referenced by RELATIVE name. Remote URLs pass through untouched; everything
// else is resolved against the public dir via staticFile().
export const resolveSrc = (src: string): string => {
  if (/^(https?:|data:|blob:)/i.test(src)) return src;
  return staticFile(src);
};
