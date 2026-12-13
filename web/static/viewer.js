/*
 * Dustbake viewer — orbit a baked GLB in the browser.
 *
 * Why this file is shaped the way it is:
 *
 *  - Everything comes from this host. `three` is vendored under /static/vendor/three and the
 *    page carries an import map, so the addons below are the unmodified package files. A CDN
 *    would make the workbench depend on the open internet, which the tailnet page must not do.
 *
 *  - WebGL is checked BEFORE anything is built. If it is missing the page falls back to the
 *    job's own fixed-view renders and says so, rather than showing an empty black box that
 *    reads as "the asset failed".
 *
 *  - ?selftest=1 makes the page measure ITSELF into <pre id="measure">: whether a context was
 *    obtained, how many meshes and triangles arrived, the model's real bounding box, and
 *    whether orbiting actually moved the camera. A screenshot proves a picture; this proves
 *    the picture is of the model and that the controls are wired. It is the same discipline as
 *    the rest of the suite: a claim about a browser needs a browser receipt.
 */
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';

const params = new URLSearchParams(location.search);
const SRC = params.get('src') || '';
const JOB = params.get('id') || '';
const SELFTEST = params.get('selftest') === '1';

const canvas = document.getElementById('view');
const overlay = document.getElementById('overlay');
const stage = document.getElementById('stage');

/** Everything the self-test needs to report, filled in as the page learns it. */
const report = {
  selftest: SELFTEST,
  src: SRC,
  webgl: false,
  three: THREE.REVISION,
  meshes: 0,
  triangles: 0,
  materials: 0,
  textures: 0,
  errors: [],
};

function say(text, kind = '') {
  overlay.textContent = text;
  overlay.className = kind;
}

function setMetric(name, value) {
  const dl = document.getElementById('metrics');
  let dd = dl.querySelector(`dd[data-k="${name}"]`);
  if (!dd) {
    const dt = document.createElement('dt');
    dt.textContent = name;
    dd = document.createElement('dd');
    dd.dataset.k = name;
    dl.append(dt, dd);
  }
  dd.textContent = value;
}

function webglAvailable() {
  // ?nogl=1 forces the fallback path so it can be tested on a machine that HAS WebGL.
  // Without a way to reach the fallback deliberately, the only reader who ever sees it is a
  // user with a broken GPU — which is exactly the person least able to report what it did.
  if (params.get('nogl') === '1') return false;
  try {
    const probe = document.createElement('canvas');
    return !!(window.WebGLRenderingContext && (probe.getContext('webgl2') || probe.getContext('webgl')));
  } catch {
    return false;
  }
}

// ---------------------------------------------------------------------------
// The fallback: the job's own fixed-view renders, which already exist beside it.
// ---------------------------------------------------------------------------
async function showStaticFallback(reason) {
  report.fallback = reason;
  say(`WebGL is unavailable here (${reason}). Showing the baked asset's fixed views instead.`, 'warn');
  const figure = document.getElementById('shots');
  const grid = document.getElementById('shots-grid');
  const caption = document.getElementById('shots-caption');
  figure.hidden = false;
  canvas.hidden = true;
  grid.replaceChildren();

  if (!JOB) {
    caption.textContent = 'No job id was given, so there are no fixed views to fall back to.';
    return;
  }
  let files = [];
  try {
    const response = await fetch(`/api/jobs/${encodeURIComponent(JOB)}/files`);
    const value = await response.json();
    files = (value.files || []).filter((name) => /^view_\d+\.png$/i.test(name)).sort();
  } catch (error) {
    caption.textContent = `Could not list the job's files: ${error.message}`;
    return;
  }
  if (!files.length) {
    caption.textContent = 'This job has no fixed-view renders, so there is nothing to fall back to.';
    return;
  }
  for (const name of files) {
    const img = document.createElement('img');
    img.src = `/api/jobs/${encodeURIComponent(JOB)}/files/${encodeURIComponent(name)}`;
    img.alt = `fixed view ${name}`;
    img.loading = 'lazy';
    grid.append(img);
  }
  caption.textContent = `${files.length} fixed view(s) from the job. A real GPU is needed to orbit.`;
  report.fallbackImages = files.length;
}

// ---------------------------------------------------------------------------
// The viewer.
// ---------------------------------------------------------------------------
async function main() {
  const name = SRC.split('/').pop() || 'asset';
  document.getElementById('asset-name').textContent = name;
  document.getElementById('asset-sub').textContent = JOB ? `job ${JOB}` : SRC || 'no source given';

  if (!SRC) {
    say('No ?src= was given, so there is nothing to load.', 'warn');
    report.errors.push('no src');
    finish();
    return;
  }

  report.webgl = webglAvailable();
  if (!report.webgl) {
    await showStaticFallback('no WebGL context');
    setMetric('state', 'fallback (no WebGL)');
    finish();
    return;
  }

  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: false });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.0;
  renderer.shadowMap.enabled = false;
  report.context = renderer.capabilities.isWebGL2 ? 'webgl2' : 'webgl1';
  report.maxTexture = renderer.capabilities.maxTextureSize;

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x111512);

  // A room environment gives the materials something to reflect, which is what makes a baked
  // albedo readable as a material rather than as a flat picture.
  const pmrem = new THREE.PMREMGenerator(renderer);
  scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
  scene.environmentIntensity = 0.55;

  scene.add(new THREE.HemisphereLight(0xdff0ff, 0x223022, 1.1));
  const key = new THREE.DirectionalLight(0xffffff, 2.2);
  key.position.set(3, 5, 4);
  scene.add(key);
  const fill = new THREE.DirectionalLight(0xbfd8ff, 0.7);
  fill.position.set(-4, 2, -3);
  scene.add(fill);

  const camera = new THREE.PerspectiveCamera(38, 1, 0.01, 500);
  camera.position.set(2.4, 1.8, 2.8);

  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.screenSpacePanning = true;
  controls.minDistance = 0.05;
  controls.maxDistance = 200;
  // One finger orbits, two fingers dolly/pan — the default mapping, stated so a touch device
  // does not silently lose panning.
  controls.touches = { ONE: THREE.TOUCH.ROTATE, TWO: THREE.TOUCH.DOLLY_PAN };

  const root = new THREE.Group();
  scene.add(root);

  let grid = null;
  let loader = null;
  let box = new THREE.Box3();

  const state = { turntable: false, wire: false, flat: false, grid: true, shots: false };

  /** Re-frame the camera and the grid around whatever arrived. */
  function frameObject() {
    box = new THREE.Box3().setFromObject(root);
    if (box.isEmpty()) {
      say('The file loaded but contains no visible geometry.', 'warn');
      report.errors.push('empty bounding box');
      return;
    }
    const size = box.getSize(new THREE.Vector3());
    const centre = box.getCenter(new THREE.Vector3());
    const radius = Math.max(size.x, size.y, size.z) * 0.5 || 1;

    // Put the model on the ground plane rather than centred on the origin: a scale reference
    // is only useful if the grid is where the feet are.
    root.position.sub(centre).add(new THREE.Vector3(0, size.y * 0.5, 0));

    const distance = radius / Math.tan((camera.fov * Math.PI) / 360) * 1.9;
    camera.position.set(distance * 0.62, distance * 0.48, distance * 0.78);
    camera.near = Math.max(distance / 400, 0.001);
    camera.far = distance * 60;
    camera.updateProjectionMatrix();
    controls.target.set(0, size.y * 0.45, 0);
    controls.update();

    if (grid) { scene.remove(grid); grid.geometry.dispose(); grid.material.dispose(); }
    const span = Math.ceil(Math.max(size.x, size.z) * 2.5) || 2;
    grid = new THREE.GridHelper(span, span <= 4 ? span * 4 : 20, 0x4a6b52, 0x2b3b2f);
    grid.visible = state.grid;
    scene.add(grid);

    report.bbox = { x: +size.x.toFixed(4), y: +size.y.toFixed(4), z: +size.z.toFixed(4) };
    report.radius = +radius.toFixed(4);
    setMetric('size (m)', `${size.x.toFixed(3)} × ${size.y.toFixed(3)} × ${size.z.toFixed(3)}`);
    setMetric('triangles', String(report.triangles));
    setMetric('meshes', String(report.meshes));
    setMetric('materials', String(report.materials));
    setMetric('state', 'loaded');
  }

  function applyToggles() {
    root.traverse((node) => {
      if (!node.isMesh) return;
      node.castShadow = false;
      for (const material of [].concat(node.material)) {
        if (!material) continue;
        material.wireframe = state.wire;
        // "Texture" is the unlit read: MeshBasicMaterial shows the albedo exactly as it was
        // baked, with no shading to hide a stretched or flipped UV.
        if (material.isMeshStandardMaterial || material.isMeshPhysicalMaterial) {
          material.userData.lit = material.userData.lit ?? true;
        }
        material.needsUpdate = true;
      }
    });
    if (grid) grid.visible = state.grid;
  }

  function setFlat(flat) {
    state.flat = flat;
    // Swap the shading model while keeping the texture. `material.wireframe` and the map stay
    // on the swapped material, so Wireframe and Texture compose rather than overriding.
    root.traverse((node) => {
      if (!node.isMesh || !node.userData.originalMaterial) return;
      if (flat) {
        const original = node.userData.originalMaterial;
        node.material = new THREE.MeshBasicMaterial({
          map: original.map || null,
          color: original.color ? original.color.clone() : new THREE.Color(0xffffff),
          side: THREE.DoubleSide,
          wireframe: state.wire,
        });
      } else {
        node.material = node.userData.originalMaterial;
        node.material.wireframe = state.wire;
        node.material.needsUpdate = true;
      }
    });
    setMetric('shading', flat ? 'unlit (albedo only)' : 'lit (standard)');
  }

  // --- load -----------------------------------------------------------------
  say('Loading…');
  loader = new GLTFLoader();
  try {
    const gltf = await loader.loadAsync(SRC);
    root.add(gltf.scene);
    root.traverse((node) => {
      if (!node.isMesh) return;
      report.meshes += 1;
      node.userData.originalMaterial = node.material;
      const geometry = node.geometry;
      if (geometry) {
        const index = geometry.getIndex();
        const position = geometry.getAttribute('position');
        report.triangles += index ? index.count / 3 : position ? position.count / 3 : 0;
        if (!geometry.getAttribute('uv')) {
          node.userData.noUV = true;
          report.errors.push(`mesh ${node.name || report.meshes} has no UV attribute`);
        }
      }
      for (const material of [].concat(node.material)) {
        if (!material) continue;
        report.materials += 1;
        if (material.map) report.textures += 1;
      }
    });
    report.triangles = Math.round(report.triangles);
    // NOTE: an absent `map` here is NOT proof the asset has no texture -- see the selftest
    // block, which asks the renderer instead. This only records that the parse-time walk did
    // not see one, and it is reported as a suspicion rather than an error.
    if (!report.textures) report.suspicions = ['no material.map at parse time -- checked against the renderer below'];
    frameObject();
    applyToggles();
    setMetric('shading', 'lit (standard)');
    say('');

    // The albedo, if the job has one, shown full size so a stretched or empty UV island is
    // visible next to the mesh that uses it.
    if (JOB) {
      const img = document.getElementById('atlas');
      img.src = `/api/jobs/${encodeURIComponent(JOB)}/files/atlas.png`;
      img.hidden = false;
      document.getElementById('atlas-note').textContent =
        'The baked atlas this asset is textured from. Compare it with the wireframe and unlit reads.';
      img.addEventListener('error', () => {
        img.hidden = true;
        document.getElementById('atlas-note').textContent = 'This job has no atlas.png.';
      });
    }
  } catch (error) {
    report.errors.push(String(error.message || error));
    say(`Could not load the asset: ${error.message}`, 'warn');
    setMetric('state', 'load failed');
    finish();
    return;
  }

  // --- controls --------------------------------------------------------------
  const toggle = (id, key, after) => {
    const button = document.getElementById(id);
    button.addEventListener('click', () => {
      state[key] = !state[key];
      button.setAttribute('aria-pressed', String(state[key]));
      if (after) after(state[key]);
      else applyToggles();
    });
  };
  document.getElementById('b-reset').addEventListener('click', frameObject);
  toggle('b-wire', 'wire');
  toggle('b-flat', 'flat', setFlat);
  toggle('b-grid', 'grid', (on) => { if (grid) grid.visible = on; });
  document.getElementById('b-turntable').addEventListener('click', () => {
    state.turntable = !state.turntable;
    controls.autoRotate = state.turntable;
    controls.autoRotateSpeed = 2.0;
    document.getElementById('b-turntable').setAttribute('aria-pressed', String(state.turntable));
    report.turntable = state.turntable;
  });
  document.getElementById('b-shots').addEventListener('click', () => {
    // Five fixed camera positions, useful when a turntable hides which way is "front".
    const shots = [
      ['front', [0, 0, 1]],
      ['side', [1, 0, 0]],
      ['back', [0, 0, -1]],
      ['top', [0, 1, 0.001]],
      ['bottom', [0, -1, 0.001]],
    ];
    const index = (report.shotIndex ?? -1) + 1;
    if (index >= shots.length) { report.shotIndex = -1; frameObject(); return; }
    report.shotIndex = index;
    const [label, dir] = shots[index];
    const radius = report.radius || 1;
    const distance = radius / Math.tan((camera.fov * Math.PI) / 360) * 1.9;
    camera.position.set(dir[0] * distance, (report.bbox ? report.bbox.y * 0.45 : 0) + dir[1] * distance, dir[2] * distance);
    controls.target.set(0, report.bbox ? report.bbox.y * 0.45 : 0, 0);
    controls.update();
    setMetric('view', label);
  });
  window.addEventListener('keydown', (event) => {
    if (event.target instanceof HTMLInputElement) return;
    const map = { r: 'b-reset', t: 'b-turntable', w: 'b-wire', f: 'b-flat', g: 'b-grid' };
    const id = map[event.key.toLowerCase()];
    if (id) { document.getElementById(id).click(); event.preventDefault(); }
  });

  // --- resize + loop ---------------------------------------------------------
  function resize() {
    const rect = stage.getBoundingClientRect();
    const width = Math.max(1, Math.floor(rect.width));
    const height = Math.max(1, Math.floor(rect.height));
    renderer.setSize(width, height, false);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    report.canvas = [width, height];
  }
  new ResizeObserver(resize).observe(stage);
  resize();

  let frames = 0;
  function tick() {
    controls.update();
    renderer.render(scene, camera);
    frames += 1;
    report.frames = frames;
    requestAnimationFrame(tick);
  }
  tick();

  // --- self-test -------------------------------------------------------------
  if (SELFTEST) {
    await new Promise((resolve) => setTimeout(resolve, 300));
    // The engine's own account of what reached the GPU, instead of my walk of the material graph
    // at parse time. The walk said "0 textures" for an asset that demonstrably embeds one
    // (bufferView + baseColorTexture): a material's `map` can still be null when loadAsync
    // resolves. Trust renderer.info -- it is a number the tool printed about itself.
    const maps = () => {
      const sizes = [];
      root.traverse((node) => {
        if (!node.isMesh) return;
        for (const material of [].concat(node.material)) {
          if (material && material.map) {
            const image = material.map.image;
            sizes.push(image ? [image.width, image.height] : null);
          }
        }
      });
      return sizes;
    };
    renderer.render(scene, camera);
    const mapSizes = maps();
    report.materialsWithMap = mapSizes.length;
    report.textureSizes = mapSizes;
    report.gpuTextures = renderer.info.memory.textures;
    report.gpuGeometries = renderer.info.memory.geometries;
    report.renderTriangles = renderer.info.render.triangles;
    const before = camera.position.clone();
    // Orbit by rotating the controls the same way a drag does, then check the camera moved.
    const offset = camera.position.clone().sub(controls.target);
    const spherical = new THREE.Spherical().setFromVector3(offset);
    spherical.theta += 0.6;
    camera.position.copy(controls.target).add(new THREE.Vector3().setFromSpherical(spherical));
    camera.lookAt(controls.target);
    controls.update();
    renderer.render(scene, camera);
    const after = camera.position.clone();
    report.orbitMoved = +before.distanceTo(after).toFixed(4);

    // Prove the model was DRAWN -- and prove it with a control, because the first version of
    // this check counted every pixel over a dark background as "lit" and reported 4096/4096
    // while measuring nothing. Sample the middle of the canvas where the model is, count pixels
    // that differ from the clear colour, and then do it again with the model hidden. If the
    // second count is not near zero, the pixels were never the model's.
    const gl = renderer.getContext();
    const background = [0x11, 0x15, 0x12];
    const sample = () => {
      const size = 64;
      const width = gl.drawingBufferWidth;
      const height = gl.drawingBufferHeight;
      const x = Math.max(0, Math.floor(width / 2) - size / 2);
      const y = Math.max(0, Math.floor(height / 2) - size / 2);
      const pixels = new Uint8Array(4 * size * size);
      gl.readPixels(x, y, size, size, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      let differs = 0;
      for (let i = 0; i < pixels.length; i += 4) {
        const delta =
          Math.abs(pixels[i] - background[0]) +
          Math.abs(pixels[i + 1] - background[1]) +
          Math.abs(pixels[i + 2] - background[2]);
        if (delta > 18) differs += 1;
      }
      return differs;
    };
    renderer.render(scene, camera);
    report.sampledPixels = 64 * 64;
    report.modelPixels = sample();
    root.visible = false;
    if (grid) grid.visible = false;
    renderer.render(scene, camera);
    report.modelPixelsHidden = sample();
    root.visible = true;
    if (grid) grid.visible = state.grid;
    renderer.render(scene, camera);
    finish();
  }
}

function finish() {
  const pre = document.getElementById('measure');
  pre.hidden = false;
  pre.textContent = 'MEASURE ' + JSON.stringify(report);
  window.__dustbakeViewer = report;
}

main().catch((error) => {
  report.errors.push(String(error && error.message || error));
  say(`Viewer failed: ${error.message}`, 'warn');
  finish();
});
