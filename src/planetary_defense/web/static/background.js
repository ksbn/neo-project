// The background video (media/space.webm or media/space.mp4, poster media/space-poster.jpg). All optional:
// until a file is there, or when the viewer prefers reduced motion or saves data, the CSS cosmos stays.
//
// The poster is the background from the first paint (app.css). <html> gets "has-video" once the video actually
// plays, and "no-backdrop" if the poster can't load: then the CSS cosmos shows, so a missing file never leaves
// a black page.
// The file is chosen up front (exists + playable) rather than with <source> fallbacks: a missing first
// <source> can leave a browser stuck on it instead of trying the next one.

export const VIDEOS = [["media/space.webm", "video/webm"], ["media/space.mp4", "video/mp4"]];

async function exists(url) {
  try {
    return (await fetch(url, { method: "HEAD" })).ok;
  } catch {
    return false;
  }
}

export async function startBackground(video = document.getElementById("bg-video")) {
  if (!video) return;
  const root = document.documentElement;
  // A phone gets the poster only: the video costs mobile data and battery, and the glass blur over a moving
  // picture makes scrolling stutter on mid-range phones.
  const phone = matchMedia("(max-width: 640px), (pointer: coarse) and (max-width: 1024px)").matches;
  const calm = matchMedia("(prefers-reduced-motion: reduce)").matches || Boolean(navigator.connection?.saveData) || phone;

  if (video.poster) {
    const still = new Image();  // already loading for the CSS background: this only notices a failure
    still.onerror = () => root.classList.add("no-backdrop");
    still.src = video.poster;
  } else {
    root.classList.add("no-backdrop");
  }
  if (calm) return;  // the poster (if any) is the whole background

  let chosen = null;
  for (const [url, type] of VIDEOS) {
    if (video.canPlayType(type) && await exists(url)) { chosen = url; break; }
  }
  if (!chosen) return;  // no video yet: the poster or the cosmos stays

  const shown = () => root.classList.add("has-video");
  video.addEventListener("playing", shown);
  video.addEventListener("timeupdate", shown, { once: true });
  video.addEventListener("error", () => root.classList.remove("has-video"));
  video.preload = "auto";
  video.src = chosen;
  video.play().then(shown, () => {});  // autoplay refused: the still or the cosmos stays

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) video.pause();
    else if (root.classList.contains("has-video")) video.play().catch(() => {});
  });
}
