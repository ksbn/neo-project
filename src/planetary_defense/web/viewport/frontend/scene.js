// Orbital viewport. Draws what Python computed (see bridge.py); it does no orbital math itself.
//
// Payload positions are in the J2000 ecliptic frame (x towards the March equinox, z towards the
// ecliptic pole). three.js is y-up, so the ecliptic is drawn as the horizontal plane:
// (x, y, z) -> (x, z, -y).
//
// Earth view: distances from Earth are compressed (logarithmic) so Earth, the Moon's 1 LD ring and
// asteroids tens of LD away fit on one screen; directions are kept. The legend says so. Sunlight, the Moon's
// place and Earth's tilt and rotation are real, for 12:00 UTC on the pass date (computed in domain/sky.py).
// Sun view: lit by the Sun itself, with the inner planets (and Jupiter when the orbit reaches it) for scale.

const payload = JSON.parse(document.getElementById("payload").textContent);
const viewport = document.getElementById("viewport");
const legend = document.getElementById("legend");
const notice = document.getElementById("notice");
const TEXTURES = "__TEXTURE_BASE__";

function showNotice(message) {
  notice.textContent = message;
  notice.hidden = false;
}

let THREE;
let OrbitControls;
try {
  THREE = await import("three");
  ({ OrbitControls } = await import("three/addons/controls/OrbitControls.js"));
} catch (error) {
  showNotice("The 3D view could not load three.js. Everything else on the page still works.");
  throw error;
}

const PALETTE = { teal: 0x8ec5ff, ring: 0xdfe8ff, selected: payload.hazardous ? 0xff7a5c : 0xf3c46b };  // ice blue, gold (theme.py)
const CONTEXT_COLORS = [0xf2c94c, 0xf2994a, 0x8ec5ff, 0x56ccf2, 0x6fcf97, 0xff7aa2];
const ecl = ([x, y, z]) => new THREE.Vector3(x, z, -y);
const fmt = (value, digits = 2) => Number(value).toFixed(digits);
const escapeHtml = (text) =>
  String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// --------------------------------------------------------------------------- //
// Renderer, camera, controls, background
// --------------------------------------------------------------------------- //

let renderer;
try {
  renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
} catch (error) {
  showNotice("This browser can't draw WebGL, so the 3D view is unavailable.");
  throw error;
}
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
renderer.setClearColor(0x000000, 0);  // transparent: the dashboard's sky and video are the background
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.toneMapping = THREE.ACESFilmicToneMapping;  // soft highlights on the day side; UI colours opt out
renderer.toneMappingExposure = 1.15;
viewport.prepend(renderer.domElement);

const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(42, 1, 0.01, 5000);
const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;
// On a touch screen the scene is more than half the phone's height: if one finger rotated it, the page could
// not be scrolled past it. One finger scrolls the page; two fingers rotate and pinch to zoom.
if (matchMedia("(pointer: coarse)").matches) {
  controls.touches = { ONE: null, TWO: THREE.TOUCH.DOLLY_ROTATE };
  renderer.domElement.style.touchAction = "pan-y";
}

function resize() {
  const { clientWidth: w, clientHeight: h } = viewport;
  renderer.setSize(w, h, false);
  renderer.domElement.style.width = `${w}px`;
  renderer.domElement.style.height = `${h}px`;
  camera.aspect = w / Math.max(h, 1);
  camera.updateProjectionMatrix();
}
new ResizeObserver(resize).observe(viewport);
resize();

// Space is dark: a faint fill so the night side of a rock is just visible. Each view brings its own Sun.
scene.add(new THREE.AmbientLight(0xb8c6ff, 0.06));

// --------------------------------------------------------------------------- //
// Drawing helpers
// --------------------------------------------------------------------------- //

// Glows add light without covering what's behind: the canvas is transparent (the dashboard's sky shows
// through), and three.js's AdditiveBlending also adds to the canvas's alpha, which turned every glow into a
// dark veil over the background. This adds to the colour only.
const ADDITIVE = { blending: THREE.CustomBlending, blendSrc: THREE.SrcAlphaFactor, blendDst: THREE.OneFactor,
                   blendSrcAlpha: THREE.ZeroFactor, blendDstAlpha: THREE.OneFactor };

const loader = new THREE.TextureLoader();
loader.setCrossOrigin("anonymous");
function texture(file, onLoad) {
  loader.load(`${TEXTURES}${file}`, (tex) => { tex.colorSpace = THREE.SRGBColorSpace; onLoad(tex); }, undefined, () => {});
}

function line(points, color, { dashed = false, opacity = 1 } = {}) {
  const geometry = new THREE.BufferGeometry().setFromPoints(points);
  const material = dashed
    ? new THREE.LineDashedMaterial({ color, dashSize: 0.12, gapSize: 0.08, transparent: true, opacity, toneMapped: false })
    : new THREE.LineBasicMaterial({ color, transparent: opacity < 1, opacity, toneMapped: false });
  const object = new THREE.Line(geometry, material);
  if (dashed) object.computeLineDistances();
  return object;
}

function ringPoints(radius, segments = 180) {
  const points = [];
  for (let i = 0; i <= segments; i++) {
    const a = (i / segments) * Math.PI * 2;
    points.push(new THREE.Vector3(radius * Math.cos(a), 0, radius * Math.sin(a)));
  }
  return points;
}

// A ring of evenly spaced dots, like the dot matrices on the dashboard's windows.
function dottedRing(radius, color = 0xffffff, opacity = 0.55) {
  const count = Math.max(48, Math.round(radius * 34));
  const geometry = new THREE.BufferGeometry().setFromPoints(ringPoints(radius, count).slice(0, count));
  return new THREE.Points(geometry, new THREE.PointsMaterial({ color, size: 2.2, sizeAttenuation: false,
                                                                transparent: true, opacity, depthWrite: false,
                                                                toneMapped: false }));
}

// A glowing tube: a bright core and a soft, additive halo.
function glowTube(points, color, core, halo, haloOpacity, coreOpacity = 1) {
  const group = new THREE.Group();
  const curve = new THREE.CatmullRomCurve3(points);
  const segments = Math.min(points.length * 3, 600);
  group.add(new THREE.Mesh(new THREE.TubeGeometry(curve, segments, core, 8, false),
    new THREE.MeshBasicMaterial({ color, transparent: coreOpacity < 1, opacity: coreOpacity, toneMapped: false })));
  group.add(new THREE.Mesh(new THREE.TubeGeometry(curve, segments, halo, 8, false),
    new THREE.MeshBasicMaterial({ color, transparent: true, opacity: haloOpacity, ...ADDITIVE,
                                  depthWrite: false, toneMapped: false })));
  return group;
}

function glowRing(radius, color, core, halo) {
  const group = new THREE.Group();
  const flat = (mesh) => { mesh.rotation.x = Math.PI / 2; return mesh; };
  group.add(flat(new THREE.Mesh(new THREE.TorusGeometry(radius, core, 12, 220),
    new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.55, toneMapped: false }))));
  group.add(flat(new THREE.Mesh(new THREE.TorusGeometry(radius, halo, 12, 220),
    new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.1, ...ADDITIVE,
                                  depthWrite: false, toneMapped: false }))));
  return group;
}

// A lumpy, faceted rock lit by the Sun (so it shows a phase). The lumps are a fixed function of position,
// so neighbouring faces share their corners and the surface has no cracks.
function rock(radius, seed = 1) {
  const geometry = new THREE.IcosahedronGeometry(radius, 2);
  const position = geometry.attributes.position;
  const v = new THREE.Vector3();
  for (let i = 0; i < position.count; i++) {
    v.fromBufferAttribute(position, i).divideScalar(radius);
    const lump = 1 + 0.2 * Math.sin(3.1 * v.x + seed) * Math.sin(2.7 * v.y + 0.4 * seed) * Math.sin(3.4 * v.z + 2.1)
                   + 0.07 * Math.sin(8.3 * v.x + 1.7) * Math.sin(7.9 * v.z + seed);
    v.multiplyScalar(radius * lump * (1 - 0.25 * v.y * v.y));  // a little flattened, like most small asteroids
    position.setXYZ(i, v.x, v.y, v.z);
  }
  geometry.computeVertexNormals();
  return new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ color: 0x8a8178, roughness: 1, metalness: 0,
                                                                  flatShading: true }));
}

// A soft round glow (a canvas gradient on a sprite), for the Sun and the distant hint of it.
function glowSprite(color, size, opacity = 1) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 256;
  const ctx = canvas.getContext("2d");
  const g = ctx.createRadialGradient(128, 128, 0, 128, 128, 128);
  g.addColorStop(0, "rgba(255,255,255,1)");
  g.addColorStop(0.18, "rgba(255,255,255,0.55)");
  g.addColorStop(0.45, "rgba(255,255,255,0.12)");
  g.addColorStop(1, "rgba(255,255,255,0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, 256, 256);
  const map = new THREE.CanvasTexture(canvas);
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map, color, transparent: true, opacity, depthWrite: false,
                                                             ...ADDITIVE, toneMapped: false }));
  sprite.scale.set(size, size, 1);
  return sprite;
}

// A 1x1 texture of one colour: what a shader samples until the real texture has loaded.
function plain(r, g, b) {
  const t = new THREE.DataTexture(new Uint8Array([r, g, b, 255]), 1, 1);
  t.colorSpace = THREE.SRGBColorSpace;
  t.needsUpdate = true;
  return t;
}

// A text label that stays the same size on screen, in spaced mono caps with a soft shadow (it sits over
// the background video); `boxed` draws a frosted pill behind it.
function label(text, color = "#eef3ff", place = "right", boxed = false) {
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d");
  const font = '500 24px "SF Mono", ui-monospace, Menlo, Consolas, monospace';
  const caps = String(text).toUpperCase();
  ctx.font = font;
  ctx.letterSpacing = "5px";
  const pad = boxed ? 22 : 10;
  canvas.width = Math.ceil(ctx.measureText(caps).width) + pad * 2;
  canvas.height = boxed ? 52 : 40;
  ctx.font = font;
  ctx.letterSpacing = "5px";
  if (boxed) {
    ctx.fillStyle = "rgba(255, 255, 255, 0.16)";
    ctx.strokeStyle = "rgba(255, 255, 255, 0.4)";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.roundRect(1, 1, canvas.width - 2, canvas.height - 2, canvas.height / 2);
    ctx.fill();
    ctx.stroke();
  }
  ctx.shadowColor = "rgba(0, 0, 0, 0.7)";
  ctx.shadowBlur = 6;
  ctx.fillStyle = color;
  ctx.textBaseline = "middle";
  ctx.fillText(caps, pad, canvas.height / 2 + 1);
  const map = new THREE.CanvasTexture(canvas);
  map.colorSpace = THREE.SRGBColorSpace;
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map, depthTest: false, sizeAttenuation: false,
                                                             toneMapped: false }));
  const height = boxed ? 0.04 : 0.03;
  sprite.scale.set((height * canvas.width) / canvas.height, height, 1);
  const centers = { right: [0, 0.5], beside: [-0.08, 0.5], above: [0.5, -0.6], below: [0.5, 1.6], left: [1, 0.5] };
  sprite.center.set(...centers[place]);
  sprite.renderOrder = 10;
  return sprite;
}

// --------------------------------------------------------------------------- //
// Earth-centred view (compressed lunar distances)
// --------------------------------------------------------------------------- //

const EARTH_R = 1;
const displayRadius = (ld) => EARTH_R + 0.9 * Math.log1p(1.7 * ld);
function toDisplay(p) {
  const v = ecl(p);
  const d = v.length();
  return d === 0 ? v : v.multiplyScalar(displayRadius(d) / d);
}

// Earth: day map in sunlight, city lights on the night side, the Sun's glint on the oceans, and the blue of
// the atmosphere towards the edge. Sampled textures are linear (three.js decodes sRGB); the output chunks
// apply tone mapping and sRGB like the built-in materials do.
const EARTH_VERTEX = `
  varying vec2 vUv;
  varying vec3 vNormalW;
  varying vec3 vPositionW;
  void main() {
    vUv = uv;
    vNormalW = normalize(mat3(modelMatrix) * normal);
    vec4 world = modelMatrix * vec4(position, 1.0);
    vPositionW = world.xyz;
    gl_Position = projectionMatrix * viewMatrix * world;
  }`;
const EARTH_FRAGMENT = `
  uniform sampler2D dayMap;
  uniform sampler2D nightMap;
  uniform sampler2D oceanMap;
  uniform vec3 sunDirection;
  varying vec2 vUv;
  varying vec3 vNormalW;
  varying vec3 vPositionW;
  void main() {
    vec3 n = normalize(vNormalW);
    vec3 v = normalize(cameraPosition - vPositionW);
    float cosSun = dot(n, sunDirection);
    float day = smoothstep(-0.12, 0.22, cosSun);              // a soft twilight band at the terminator
    vec3 colour = texture2D(dayMap, vUv).rgb * (0.015 + 1.25 * max(cosSun, 0.0));
    vec3 night = texture2D(nightMap, vUv).rgb;
    float lights = smoothstep(0.015, 0.25, max(night.r, max(night.g, night.b)));  // the map's blue base is dropped
    colour += vec3(1.0, 0.72, 0.38) * lights * 0.9 * (1.0 - day);
    float ocean = texture2D(oceanMap, vUv).r;
    vec3 h = normalize(sunDirection + v);
    colour += vec3(1.0, 0.93, 0.8) * ocean * pow(max(dot(n, h), 0.0), 180.0) * 0.35 * day;
    float rim = pow(1.0 - max(dot(n, v), 0.0), 3.0);
    colour += vec3(0.28, 0.55, 1.0) * rim * 0.7 * smoothstep(-0.25, 0.35, cosSun);
    gl_FragColor = vec4(colour, 1.0);
    #include <tonemapping_fragment>
    #include <colorspace_fragment>
  }`;
// The atmosphere beyond the edge: a shell seen from inside out, brightest just above the surface and only
// where the Sun shines through it.
const HALO_FRAGMENT = `
  uniform vec3 sunDirection;
  varying vec3 vNormalW;
  varying vec3 vPositionW;
  void main() {
    vec3 n = normalize(vNormalW);
    vec3 v = normalize(cameraPosition - vPositionW);
    float edge = smoothstep(0.0, 0.42, -dot(n, v));
    float lit = smoothstep(-0.35, 0.45, dot(n, sunDirection));
    gl_FragColor = vec4(vec3(0.3, 0.58, 1.0) * edge * edge * lit * 0.9, 1.0);
  }`;

// Turns a sphere so that its map's longitude 0 points along `greenwich` and its north pole along `north`.
// (three.js's sphere puts longitude 0 on +x, 90 degrees east on -z and the pole on +y.)
function orient(object, north, greenwich) {
  const east = new THREE.Vector3().crossVectors(north, greenwich);
  object.quaternion.setFromRotationMatrix(new THREE.Matrix4().makeBasis(greenwich, north, east.negate()));
}

function buildEarthView(e) {
  const group = new THREE.Group();
  const sunDirection = ecl(e.sun_direction).normalize();
  const north = ecl(e.earth_north).normalize();
  const greenwich = ecl(e.earth_greenwich).normalize();

  const sun = new THREE.DirectionalLight(0xfff4e6, 2.6);
  sun.position.copy(sunDirection).multiplyScalar(50);
  group.add(sun);

  const uniforms = { dayMap: { value: plain(40, 90, 160) }, nightMap: { value: plain(0, 0, 0) },
                     oceanMap: { value: plain(0, 0, 0) }, sunDirection: { value: sunDirection } };
  const earth = new THREE.Mesh(new THREE.SphereGeometry(EARTH_R, 96, 48),
    new THREE.ShaderMaterial({ uniforms, vertexShader: EARTH_VERTEX, fragmentShader: EARTH_FRAGMENT }));
  orient(earth, north, greenwich);
  texture("earth_atmos_2048.jpg", (map) => { uniforms.dayMap.value = map; });
  texture("earth_lights_2048.png", (map) => { uniforms.nightMap.value = map; });
  texture("earth_specular_2048.jpg", (map) => { uniforms.oceanMap.value = map; });

  // Clouds turn with Earth's axis but drift slowly on their own; they are lit by the same Sun.
  const clouds = new THREE.Mesh(new THREE.SphereGeometry(EARTH_R * 1.01, 96, 48),
    new THREE.MeshStandardMaterial({ transparent: true, opacity: 0, depthWrite: false, roughness: 1 }));
  const cloudLayer = new THREE.Group();
  orient(cloudLayer, north, greenwich);
  cloudLayer.add(clouds);
  texture("earth_clouds_1024.png", (map) => {
    clouds.material.map = map;
    clouds.material.opacity = 0.85;
    clouds.material.needsUpdate = true;
  });
  const halo = new THREE.Mesh(new THREE.SphereGeometry(EARTH_R * 1.12, 64, 32),
    new THREE.ShaderMaterial({ uniforms: { sunDirection: { value: sunDirection } }, vertexShader: EARTH_VERTEX,
                               fragmentShader: HALO_FRAGMENT, side: THREE.BackSide, transparent: true,
                               ...ADDITIVE, depthWrite: false }));
  group.add(earth, cloudLayer, halo);

  // The Moon's distance as a faint 1 LD ring, and the Moon where it really was, near side towards Earth, lit by
  // the Sun (so its phase is right). Its distance varies from about 0.94 to 1.06 LD, so it sits near the ring.
  const moonOrbit = displayRadius(1);
  group.add(glowRing(moonOrbit, PALETTE.ring, 0.006, 0.04));
  const moon = new THREE.Mesh(new THREE.SphereGeometry(0.24, 64, 32),
    new THREE.MeshStandardMaterial({ color: 0xb8b8b8, roughness: 1, metalness: 0 }));
  texture("moon_1024.jpg", (map) => {
    moon.material.map = map;
    moon.material.color.set(0xffffff);
    moon.material.needsUpdate = true;
  });
  const moonAt = ecl(e.moon);
  moon.position.copy(toDisplay(e.moon));
  const towardsEarth = moon.position.clone().negate().normalize();
  const up = new THREE.Vector3(0, 1, 0).addScaledVector(towardsEarth, -towardsEarth.y).normalize();
  moon.quaternion.setFromRotationMatrix(new THREE.Matrix4().makeBasis(
    towardsEarth, up, new THREE.Vector3().crossVectors(towardsEarth, up)));
  group.add(moon);
  const moonLabel = label(`Moon · ${fmt(moonAt.length())} LD`, "#eef3ff", "below");
  moonLabel.position.copy(moon.position).add(new THREE.Vector3(0, -0.3, 0));
  group.add(moonLabel);

  // Faint scale rings so compressed distances can still be read.
  for (const ld of [10, 50]) {
    group.add(dottedRing(displayRadius(ld), 0xffffff, ld === 10 ? 0.5 : 0.32));
    const ringLabel = label(`${ld} LD`, "rgba(238, 243, 255, 0.6)", "right");
    ringLabel.position.set(displayRadius(ld) * Math.cos(2.4), 0, displayRadius(ld) * Math.sin(2.4));
    group.add(ringLabel);
  }

  // Other asteroids with cached orbits: thinner glowing arcs, labelled at their end.
  let extent = moonOrbit + 0.5;
  const rocks = [];
  (payload.context || []).forEach((c, i) => {
    const points = c.path.map(toDisplay);
    extent = Math.max(extent, ...points.map((p) => p.length()));
    const color = CONTEXT_COLORS[i % CONTEXT_COLORS.length];
    group.add(glowTube(points, color, 0.01, 0.035, 0.18));
    const body = rock(0.07, i + 2);
    body.position.copy(toDisplay(c.closest));
    rocks.push(body);
    group.add(body);
    const tag = label(c.name, `#${color.toString(16).padStart(6, "0")}`, "above");
    tag.position.copy(points[points.length - 1]);
    group.add(tag);
  });

  // The tracked asteroid: a brighter, thicker arc, its closest point, and the moving body.
  const path = e.path.map(toDisplay);
  extent = Math.max(extent, ...path.map((p) => p.length()));
  group.add(glowTube(path, PALETTE.selected, 0.022, 0.075, 0.26));
  const closest = toDisplay(e.closest);
  group.add(line([new THREE.Vector3(), closest], 0xffffff, { dashed: true, opacity: 0.6 }));
  const closestMark = new THREE.Mesh(new THREE.SphereGeometry(0.045, 16, 8),
    new THREE.MeshBasicMaterial({ color: 0xffffff, toneMapped: false }));
  closestMark.position.copy(closest);
  group.add(closestMark);
  const missLabel = label(`${payload.name} · ${fmt(e.miss_ld)} LD`, "#ffe2b8", "beside");
  missLabel.position.copy(closest);
  group.add(missLabel);
  const body = rock(0.12);
  rocks.push(body);
  group.add(body);

  // Which way the Sun is: a soft glow far out along its direction, with a label.
  const frame = Math.max(moonOrbit + 0.6, closest.length() * 1.05);
  const sunMark = sunDirection.clone().multiplyScalar(frame * 1.35);
  const sunGlow = glowSprite(0xffd27a, frame * 0.22, 0.9);
  sunGlow.position.copy(sunMark);
  const sunLabel = label("Sun", "#ffe2a8", "below");
  sunLabel.position.copy(sunMark);
  group.add(sunGlow, sunLabel);

  // Open with the Sun off to one side, so day, night and the terminator are all in view, from the side
  // where the tracked pass comes closest.
  const flat = new THREE.Vector3(sunDirection.x, 0, sunDirection.z);
  if (flat.lengthSq() < 1e-6) flat.set(1, 0, 0);
  flat.normalize();
  const side = new THREE.Vector3(-flat.z, 0, flat.x);
  if (side.dot(closest) < 0) side.negate();
  const cameraDirection = flat.multiplyScalar(0.45).add(side).add(new THREE.Vector3(0, 0.38, 0)).normalize();

  const note = payload.approximate
    ? "No orbit available: straight-line pass at NASA's distance and speed; direction illustrative."
    : `NASA ${fmt(e.miss_ld)} LD · orbit model ${fmt(e.model_miss_ld)} LD.`;
  return {
    group,
    radius: frame,
    extent: Math.max(extent, sunMark.length()),
    distance: 2.1,
    camera: cameraDirection,
    animate(t) {
      clouds.rotation.y = t * 0.000006;
      body.position.copy(path[Math.floor((t / 9000) * path.length) % path.length]);
      rocks.forEach((r, i) => { r.rotation.y = t * 0.0004 * (1 + i * 0.13); r.rotation.x = t * 0.00017; });
    },
    legendHtml: `<b>${escapeHtml(payload.name)}</b> · pass ${e.approach_date} · ${note}
      <span class="muted">Sunlight, the Moon and Earth's tilt and rotation as at 12:00 UTC on the pass date
      (NASA gives the day only). Distances from Earth compressed (log scale) for readability; directions are true.
      ${escapeHtml(payload.provenance)}</span>`,
  };
}

// --------------------------------------------------------------------------- //
// Sun-centred orbits (astronomical units)
// --------------------------------------------------------------------------- //

const PLANET_COLORS = { Mercury: 0xa9a39b, Venus: 0xe8cf9a, Mars: 0xd0623b, Jupiter: 0xd8b48a };

// Splits a closed orbit into the runs above and below the ecliptic (three.js y > 0 or not), each run sharing
// its end point with the next so the pieces join up.
function byEclipticSide(points) {
  const runs = [];
  let run = [points[0]];
  for (let i = 1; i < points.length; i++) {
    run.push(points[i]);
    if ((points[i].y >= 0) !== (points[i - 1].y >= 0)) {
      runs.push({ above: points[i - 1].y >= 0, points: run });
      run = [points[i]];
    }
  }
  if (run.length > 1) runs.push({ above: run[run.length - 1].y >= 0, points: run });
  return runs;
}

function buildSunView(s) {
  const group = new THREE.Group();
  const asteroidPath = s.asteroid_path.map(ecl);
  const earthPath = s.earth_path.map(ecl);
  const extent = Math.max(...asteroidPath.map((p) => p.length()), ...earthPath.map((p) => p.length()));
  const planets = (s.planets || []).map((p) => ({ ...p, path: p.path.map(ecl), at: ecl(p.position) }));
  const outer = Math.max(extent, ...planets.map((p) => Math.max(...p.path.map((q) => q.length()))));

  // The Sun is the light: everything shows the phase it would have from where you look.
  group.add(new THREE.PointLight(0xfff4e0, 3.2, 0, 0));
  const sun = new THREE.Mesh(new THREE.SphereGeometry(extent * 0.03, 48, 24),
    new THREE.MeshBasicMaterial({ color: 0xfff3d1, toneMapped: false }));
  group.add(sun, glowSprite(0xffc46b, extent * 0.32, 0.85), glowSprite(0xff9a3c, extent * 0.75, 0.35));

  // Distance rings every astronomical unit on the plane of Earth's orbit; in a large scene only some are
  // labelled, so the labels don't run into each other.
  const labelEvery = outer > 3 ? 2 : 1;
  for (let au = 1; au <= Math.ceil(outer); au++) {
    group.add(line(ringPoints(au, 240), 0xa9bce8, { opacity: au === 1 ? 0.16 : 0.1 }));
    if (au % labelEvery !== 0) continue;
    const tag = label(`${au} AU`, "rgba(220, 230, 255, 0.45)", "right");
    tag.position.set(au * Math.cos(2.55), 0, au * Math.sin(2.55));
    group.add(tag);
  }

  // The planets for scale: their orbits, where they are on the date, and their names.
  for (const p of planets) {
    const color = PLANET_COLORS[p.name] || 0xcccccc;
    group.add(line(p.path, color, { opacity: 0.32 }));
    const body = new THREE.Mesh(new THREE.SphereGeometry(extent * (p.name === "Jupiter" ? 0.024 : 0.014), 24, 12),
      new THREE.MeshStandardMaterial({ color, roughness: 0.9 }));
    body.position.copy(p.at);
    group.add(body);
    if (p.at.length() < outer * 0.18) continue;  // crowded around the Sun in a large scene: the dot is enough
    const tag = label(p.name, `#${color.toString(16).padStart(6, "0")}`, "above");
    tag.position.copy(p.at);
    group.add(tag);
  }

  group.add(glowTube(earthPath, 0x56a8f5, extent * 0.0035, extent * 0.011, 0.22));
  // The asteroid's orbit: bright where it is above the plane of Earth's orbit, dim below it, so its tilt reads.
  for (const run of byEclipticSide(asteroidPath)) {
    group.add(run.above ? glowTube(run.points, PALETTE.selected, extent * 0.004, extent * 0.012, 0.25)
                        : glowTube(run.points, PALETTE.selected, extent * 0.0025, extent * 0.008, 0.08, 0.4));
  }

  const earth = new THREE.Mesh(new THREE.SphereGeometry(extent * 0.02, 48, 24),
    new THREE.MeshStandardMaterial({ color: 0x3d8bff, roughness: 0.8 }));
  texture("earth_atmos_2048.jpg", (map) => {
    earth.material.map = map;
    earth.material.color.set(0xffffff);
    earth.material.needsUpdate = true;
  });
  earth.position.copy(ecl(s.earth));
  const earthGlow = glowSprite(0x6fb3ff, extent * 0.07, 0.5);
  earthGlow.position.copy(earth.position);
  const asteroid = rock(extent * 0.016, 3);
  asteroid.position.copy(ecl(s.asteroid));
  // How far above or below Earth's orbital plane the asteroid is: a dashed drop to the plane.
  const foot = asteroid.position.clone().setY(0);
  group.add(earth, earthGlow, asteroid, line([asteroid.position, foot], PALETTE.selected, { dashed: true, opacity: 0.6 }));
  const earthLabel = label("Earth", "#bfdcff", "above");
  earthLabel.position.copy(earth.position);
  const asteroidLabel = label(payload.name, "#ffe2b8", "below");
  asteroidLabel.position.copy(asteroid.position);
  group.add(earthLabel, asteroidLabel);

  return {
    group,
    radius: extent,
    extent: outer,
    distance: 2.35,
    camera: new THREE.Vector3(0.9, 0.75, 1.1).normalize(),
    animate(t) { asteroid.rotation.y = t * 0.0004; },
    legendHtml: `<b>${escapeHtml(payload.name)}</b> · orbit${s.orbit_class ? ` (class ${escapeHtml(s.orbit_class)})` : ""}
      and Earth's, positions on ${s.date}, with ${planets.map((p) => p.name).join(", ")} for scale ·
      <span class="muted">Sun-centred, astronomical units, to scale; Sun and planets enlarged. The orbit is dimmer
      where it dips below the plane of Earth's orbit. ${escapeHtml(payload.provenance)}</span>`,
  };
}

// --------------------------------------------------------------------------- //
// Modes, camera per mode, toolbar, render loop
// --------------------------------------------------------------------------- //

const views = {};
if (payload.earth) views.earth = buildEarthView(payload.earth);
if (payload.sun) views.sun = buildSunView(payload.sun);
for (const view of Object.values(views)) {
  view.group.visible = false;
  scene.add(view.group);
}

const savedCameras = {};
let mode = null;

function fitCamera(view) {
  const radius = Math.max(view.radius, 0.5);
  controls.target.set(0, 0, 0);
  camera.position.copy(view.camera.clone().multiplyScalar(radius * view.distance));
  camera.near = radius / 500;
  camera.far = Math.max(radius, view.extent) * 400;
  camera.updateProjectionMatrix();
  controls.update();
}

function setMode(next) {
  if (!views[next] || next === mode) return;
  if (mode) {
    savedCameras[mode] = { position: camera.position.clone(), target: controls.target.clone() };
    views[mode].group.visible = false;
  }
  mode = next;
  const view = views[mode];
  view.group.visible = true;
  const saved = savedCameras[mode];
  if (saved) {
    camera.position.copy(saved.position);
    controls.target.copy(saved.target);
    controls.update();
  } else {
    fitCamera(view);
  }
  legend.innerHTML = view.legendHtml;
  for (const button of document.querySelectorAll("[data-mode]")) {
    button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
  }
}

function zoom(factor) {
  const offset = camera.position.clone().sub(controls.target).multiplyScalar(factor);
  camera.position.copy(controls.target.clone().add(offset));
  controls.update();
}

for (const button of document.querySelectorAll("[data-mode]")) {
  button.disabled = !views[button.dataset.mode];
  if (button.disabled) {
    button.title = button.dataset.mode === "earth" ? "No recorded close approach for this asteroid"
                                                   : "No orbit available for this asteroid";
  }
  button.addEventListener("click", () => setMode(button.dataset.mode));
}
document.querySelector("[data-zoom='in']").addEventListener("click", () => zoom(0.8));
document.querySelector("[data-zoom='out']").addEventListener("click", () => zoom(1.25));
document.querySelector("[data-zoom='reset']").addEventListener("click", () => fitCamera(views[mode]));
setMode(payload.default_mode);

renderer.setAnimationLoop((time) => {
  views[mode].animate(time);
  controls.update();
  renderer.render(scene, camera);
});
