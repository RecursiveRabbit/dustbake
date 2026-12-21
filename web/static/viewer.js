/*
 * The full inspector page: a thin skin over /static/mini-viewer.js.
 *
 * Everything about the scene, the lighting, the framing, the orbit controls and disposal lives
 * in mini-viewer.js, because the runs list needs the same job in a smaller window and two
 * implementations would drift. This file is: parse the URL, decide whether WebGL exists, build
 * the page's toolbar, and — with ?selftest=1 — measure the page into the DOM so a browser can
 * report on itself.
 */
import { createViewer } from './mini-viewer.js';

const params = new URLSearchParams(location.search);
const JOB = params.get('id') || '';
// Every caller links /viewer.html?id=<job>; without an explicit ?src=, load that job's baked GLB.
const SRC = params.get('src') || (JOB ? `/api/jobs/${encodeURIComponent(JOB)}/files/model_textured.glb` : '');
const SELFTEST = params.get('selftest') === '1';

const canvas = document.getElementById('view');
const overlay = document.getElementById('overlay');
const stage = document.getElementById('stage');

const report = { selftest: SELFTEST, src: SRC, job: JOB };
const say = (text, kind = '') => { overlay.textContent = text; overlay.className = kind; };
const setMetric = (name, value) => {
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
};
const finish = () => {
  const pre = document.getElementById('measure');
  pre.hidden = false;
  pre.textContent = 'MEASURE ' + JSON.stringify(report);
  window.__dustbakeViewer = report;
};

function webglAvailable() {
  // ?nogl=1 forces the fallback so it can be tested on a machine that HAS WebGL. Without a way
  // to reach it deliberately, the only reader who ever sees the fallback is the one with a
  // broken GPU — the person least able to report what it did.
  if (params.get('nogl') === '1') return false;
  try {
    const probe = document.createElement('canvas');
    return !!(window.WebGLRenderingContext && (probe.getContext('webgl2') || probe.getContext('webgl')));
  } catch {
    return false;
  }
}

async function showStaticFallback(reason) {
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
    files = ((await response.json()).files || []).filter((n) => /^view_\d+\.png$/i.test(n)).sort();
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

async function main() {
  const name = SRC.split('/').pop() || 'asset';
  document.getElementById('asset-name').textContent = name;
  document.getElementById('asset-sub').textContent = JOB ? `job ${JOB}` : SRC || 'no source given';
  if (!SRC) {
    say('No ?src= was given, so there is nothing to load.', 'warn');
    report.errors = ['no src'];
    finish();
    return;
  }
  if (!webglAvailable()) {
    report.webgl = false;
    await showStaticFallback('no WebGL context');
    setMetric('state', 'fallback (no WebGL)');
    finish();
    return;
  }

  const viewer = createViewer({ canvas, compact: false });
  if (!viewer) {
    report.webgl = false;
    await showStaticFallback('no WebGL context');
    finish();
    return;
  }
  Object.assign(report, viewer.report);
  viewer.start();

  const state = { wire: false, flat: false, grid: true, turntable: false };
  const toggle = (id, key, apply) => {
    const button = document.getElementById(id);
    button.addEventListener('click', () => {
      state[key] = !state[key];
      button.setAttribute('aria-pressed', String(state[key]));
      apply(state[key]);
    });
  };
  document.getElementById('b-reset').addEventListener('click', () => viewer.frameObject());
  toggle('b-wire', 'wire', (on) => { viewer.setWireframe(on); });
  toggle('b-flat', 'flat', (on) => { viewer.setFlat(on); setMetric('shading', on ? 'unlit (albedo only)' : 'lit (standard)'); });
  toggle('b-grid', 'grid', (on) => viewer.setGrid(on));
  document.getElementById('b-turntable').addEventListener('click', () => {
    state.turntable = !state.turntable;
    viewer.setTurntable(state.turntable);
    document.getElementById('b-turntable').setAttribute('aria-pressed', String(state.turntable));
    report.turntable = state.turntable;
  });
  const shots = ['front', 'side', 'back', 'top', 'bottom'];
  document.getElementById('b-shots').addEventListener('click', () => {
    report.shotIndex = ((report.shotIndex ?? -1) + 1) % shots.length;
    viewer.setView(shots[report.shotIndex]);
    setMetric('view', shots[report.shotIndex]);
  });
  window.addEventListener('keydown', (event) => {
    if (event.target instanceof HTMLInputElement) return;
    const map = { r: 'b-reset', t: 'b-turntable', w: 'b-wire', f: 'b-flat', g: 'b-grid' };
    const id = map[event.key.toLowerCase()];
    if (id) { document.getElementById(id).click(); event.preventDefault(); }
  });
  new ResizeObserver(() => viewer.resize()).observe(stage);
  window.addEventListener('resize', () => viewer.resize());

  say('Loading…');
  try {
    await viewer.load(SRC);
    report.meshes = viewer.report.meshes;
    report.triangles = viewer.report.triangles;
    report.materials = viewer.report.materials;
    report.textures = viewer.report.textures;
    report.bbox = viewer.report.bbox;
    report.radius = viewer.report.radius;
    setMetric('size (m)', `${report.bbox.x.toFixed(3)} × ${report.bbox.y.toFixed(3)} × ${report.bbox.z.toFixed(3)}`);
    setMetric('triangles', String(report.triangles));
    setMetric('meshes', String(report.meshes));
    setMetric('materials', String(report.materials));
    setMetric('state', 'loaded');
    setMetric('shading', 'lit (standard)');
    say('');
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
    report.errors = [...(report.errors || []), String(error.message || error)];
    say(`Could not load the asset: ${error.message}`, 'warn');
    setMetric('state', 'load failed');
    finish();
    return;
  }

  if (SELFTEST) {
    await new Promise((resolve) => setTimeout(resolve, 300));
    const before = viewer.report.loads;
    report.maxTexture = viewer.report.maxTexture;
    const sampled = viewer.sampleModelPixels();
    report.sampledPixels = 48 * 48;
    report.modelPixels = sampled.visible;
    report.modelPixelsHidden = sampled.hidden;
    report.loads = before;
    finish();
  }
}

main().catch((error) => {
  report.errors = [String((error && error.message) || error)];
  say(`Viewer failed: ${error.message}`, 'warn');
  finish();
});
