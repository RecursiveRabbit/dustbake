/*
 * mini-viewer — the shareable core behind both the full inspector page and the small
 * preview in the runs list.
 *
 * WHY THIS IS A MODULE AND NOT A COPY. The list needs a preview and the detail page needs an
 * inspector, and the obvious move is a second, smaller renderer for the list. That is the
 * second-copy fault this house files most often: the same job done twice, one of them fixed
 * later. So the scene, the lighting, the framing, the orbit controls and the disposal all live
 * here once, and `viewer.js` and `index.html` are two thin pages over it.
 *
 * THE ONE NUMBER THAT MATTERS FOR A LIST. A WebGL context is a scarce resource: browsers keep
 * on the order of 8-16 live contexts and silently drop the oldest, so one context per row makes
 * the earliest previews die on a long list — a fault that only appears after somebody has been
 * using the tool for a while. `dispose()` therefore calls `forceContextLoss()`, and the list
 * reuses ONE instance for every row it shows.
 */
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';

const BACKGROUND = 0x111512;

export function createViewer({ canvas, compact = false, onState = () => {} } = {}) {
  const report = {
    webgl: false, three: THREE.REVISION, meshes: 0, triangles: 0, materials: 0,
    textures: 0, errors: [], loads: 0, disposals: 0,
  };

  let ok = true;
  try {
    const probe = document.createElement('canvas');
    ok = !!(window.WebGLRenderingContext && (probe.getContext('webgl2') || probe.getContext('webgl')));
  } catch {
    ok = false;
  }
  if (!ok) {
    report.webgl = false;
    return null;
  }
  report.webgl = true;

  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: false });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  report.context = renderer.capabilities.isWebGL2 ? 'webgl2' : 'webgl1';

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(BACKGROUND);
  const pmrem = new THREE.PMREMGenerator(renderer);
  scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
  scene.environmentIntensity = compact ? 0.9 : 0.55;
  scene.add(new THREE.HemisphereLight(0xdff0ff, 0x223022, compact ? 1.5 : 1.1));
  const key = new THREE.DirectionalLight(0xffffff, compact ? 2.6 : 2.2);
  key.position.set(3, 5, 4);
  scene.add(key);
  const fill = new THREE.DirectionalLight(0xbfd8ff, 0.7);
  fill.position.set(-4, 2, -3);
  scene.add(fill);

  const camera = new THREE.PerspectiveCamera(compact ? 34 : 38, 1, 0.01, 500);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.screenSpacePanning = true;
  controls.minDistance = 0.05;
  controls.maxDistance = Infinity;  // framed per object in frameObject; a 672 m ship or a planet must fit
  controls.touches = { ONE: THREE.TOUCH.ROTATE, TWO: THREE.TOUCH.DOLLY_PAN };

  const root = new THREE.Group();
  scene.add(root);
  const state = { wire: false, flat: false, grid: true, turntable: false };
  let grid = null;
  let loaded = null;
  let frameHandle = 0;
  let disposed = false;

  function clearModel() {
    for (const node of [...root.children]) {
      root.remove(node);
      node.traverse?.((child) => {
        if (child.isMesh) {
          child.geometry?.dispose();
          for (const material of [].concat(child.material)) {
            if (!material) continue;
            for (const key of ['map', 'normalMap', 'roughnessMap', 'metalnessMap', 'aoMap', 'emissiveMap']) {
              material[key]?.dispose?.();
            }
            material.dispose?.();
          }
        }
      });
    }
    report.meshes = 0;
    report.triangles = 0;
    report.materials = 0;
    report.textures = 0;
  }

  function frameObject() {
    const box = new THREE.Box3().setFromObject(root);
    if (box.isEmpty()) return;
    const size = box.getSize(new THREE.Vector3());
    const centre = box.getCenter(new THREE.Vector3());
    const radius = Math.max(size.x, size.y, size.z) * 0.5 || 1;
    root.position.sub(centre).add(new THREE.Vector3(0, size.y * 0.5, 0));
    const distance = (radius / Math.tan((camera.fov * Math.PI) / 360)) * (compact ? 1.45 : 1.9);
    camera.position.set(distance * 0.62, distance * 0.48, distance * 0.78);
    camera.near = Math.max(distance / 400, 0.0001);
    camera.far = Math.max(distance * 60, radius * 8);
    camera.updateProjectionMatrix();
    controls.target.set(0, size.y * 0.45, 0);
    // Scale-aware limits: close enough to inspect a 10 cm knob, open-ended so a
    // 672 m hull or a planet can be framed and zoomed out from.
    controls.minDistance = Math.max(radius * 0.02, 0.001);
    controls.maxDistance = Infinity;
    controls.update();

    if (grid) { scene.remove(grid); grid.geometry.dispose(); grid.material.dispose(); grid = null; }
    if (!compact) {
      const span = Math.ceil(Math.max(size.x, size.z) * 2.5) || 2;
      grid = new THREE.GridHelper(span, span <= 4 ? span * 4 : 20, 0x4a6b52, 0x2b3b2f);
      grid.visible = state.grid;
      scene.add(grid);
    }
    report.bbox = { x: +size.x.toFixed(4), y: +size.y.toFixed(4), z: +size.z.toFixed(4) };
    report.radius = +radius.toFixed(4);
  }

  function applyToggles() {
    root.traverse((node) => {
      if (!node.isMesh) return;
      for (const material of [].concat(node.material)) {
        if (!material) continue;
        material.wireframe = state.wire;
        material.needsUpdate = true;
      }
    });
    if (grid) grid.visible = state.grid;
  }

  function setFlat(flat) {
    state.flat = flat;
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
  }

  const loader = new GLTFLoader();
  async function load(url) {
    if (loaded === url) return report;
    clearModel();
    const gltf = await loader.loadAsync(url);
    loaded = url;
    report.loads += 1;
    root.add(gltf.scene);
    root.traverse((node) => {
      if (!node.isMesh) return;
      report.meshes += 1;
      node.userData.originalMaterial = node.material;
      const geometry = node.geometry;
      const index = geometry?.getIndex();
      const position = geometry?.getAttribute('position');
      report.triangles += index ? index.count / 3 : position ? position.count / 3 : 0;
      if (geometry && !geometry.getAttribute('uv')) report.errors.push('a mesh has no UV attribute');
      for (const material of [].concat(node.material)) {
        if (!material) continue;
        report.materials += 1;
        if (material.map) report.textures += 1;
      }
    });
    report.triangles = Math.round(report.triangles);
    frameObject();
    applyToggles();
    if (state.flat) setFlat(true);
    onState(report);
    return report;
  }

  function resize() {
    const rect = canvas.parentElement?.getBoundingClientRect() || canvas.getBoundingClientRect();
    const width = Math.max(1, Math.floor(rect.width));
    const height = Math.max(1, Math.floor(rect.height));
    renderer.setSize(width, height, false);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    report.canvas = [width, height];
  }

  function tick() {
    if (disposed) return;
    controls.update();
    // Keep the clip planes proportional to the real viewing distance so zooming in
    // or arbitrarily far out never clips the model.
    const viewDistance = camera.position.distanceTo(controls.target);
    const near = Math.max(viewDistance / 400, 0.0001);
    const far = Math.max(viewDistance * 60, (report.radius || 1) * 8);
    if (near !== camera.near || far !== camera.far) {
      camera.near = near;
      camera.far = far;
      camera.updateProjectionMatrix();
    }
    renderer.render(scene, camera);
    frameHandle = requestAnimationFrame(tick);
  }

  /** Count pixels in the middle of the canvas that differ from the clear colour — and then
   *  again with the model hidden. The pair is the only version of this check that measures the
   *  model rather than the background. */
  function sampleModelPixels(size = 48) {
    const gl = renderer.getContext();
    const read = () => {
      const width = gl.drawingBufferWidth;
      const height = gl.drawingBufferHeight;
      const x = Math.max(0, Math.floor(width / 2) - size / 2);
      const y = Math.max(0, Math.floor(height / 2) - size / 2);
      const pixels = new Uint8Array(4 * size * size);
      gl.readPixels(x, y, size, size, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      let differs = 0;
      const bg = [(BACKGROUND >> 16) & 255, (BACKGROUND >> 8) & 255, BACKGROUND & 255];
      for (let i = 0; i < pixels.length; i += 4) {
        const delta = Math.abs(pixels[i] - bg[0]) + Math.abs(pixels[i + 1] - bg[1]) + Math.abs(pixels[i + 2] - bg[2]);
        if (delta > 18) differs += 1;
      }
      return differs;
    };
    renderer.render(scene, camera);
    const visible = read();
    const wasVisible = root.visible;
    root.visible = false;
    if (grid) grid.visible = false;
    renderer.render(scene, camera);
    const hidden = read();
    root.visible = wasVisible;
    if (grid) grid.visible = state.grid;
    renderer.render(scene, camera);
    return { visible, hidden };
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    cancelAnimationFrame(frameHandle);
    clearModel();
    controls.dispose();
    if (grid) { scene.remove(grid); grid.geometry.dispose(); grid.material.dispose(); }
    pmrem.dispose();
    scene.environment?.dispose?.();
    renderer.dispose();
    // The context is the scarce thing. Dropping the renderer is not enough: without this the
    // browser keeps the context alive and a long list exhausts them.
    renderer.forceContextLoss?.();
    report.disposals += 1;
  }

  resize();
  // The loop runs only while there is something to show, so a page with no preview open is not
  // burning a frame budget for nothing.
  const start = () => { if (!frameHandle) tick(); };
  const stop = () => { if (frameHandle) { cancelAnimationFrame(frameHandle); frameHandle = 0; } };

  return {
    report, load, frameObject, resize, dispose, sampleModelPixels, start, stop,
    setWireframe(on) { state.wire = on; applyToggles(); },
    setGrid(on) { state.grid = on; if (grid) grid.visible = on; },
    setTurntable(on) { state.turntable = on; controls.autoRotate = on; controls.autoRotateSpeed = 2.0; },
    setFlat,
    setView(name) {
      const directions = { front: [0, 0, 1], side: [1, 0, 0], back: [0, 0, -1], top: [0, 1, 0.001], bottom: [0, -1, 0.001] };
      const dir = directions[name];
      if (!dir) return;
      const distance = (report.radius || 1) / Math.tan((camera.fov * Math.PI) / 360) * 1.9;
      const lift = (report.bbox ? report.bbox.y * 0.45 : 0);
      camera.position.set(dir[0] * distance, lift + dir[1] * distance, dir[2] * distance);
      controls.target.set(0, lift, 0);
      controls.update();
    },
  };
}
