// StockSaathi GLB 3D landing visuals.
// Bundled (minified) to web/glb3d.min.js with esbuild from verified local
// packages: three r187 + GLTFLoader, GSAP 3.15.1 + ScrollTrigger.
// Build: ~/workspace/tools/video-stack/node_modules/.bin/esbuild \
//   scripts/glb3d-entry.js --bundle --minify --format=esm \
//   --alias:three=$HOME/workspace/tools/video-stack/node_modules/three/build/three.module.js \
//   --alias:three/addons/loaders/GLTFLoader.js=$HOME/workspace/tools/video-stack/node_modules/three/examples/jsm/loaders/GLTFLoader.js \
//   --alias:gsap=$HOME/workspace/tools/video-stack/node_modules/gsap/dist/gsap.min.js \
//   --alias:gsap/ScrollTrigger=$HOME/workspace/tools/video-stack/node_modules/gsap/dist/ScrollTrigger.min.js \
//   --outfile=web/glb3d.min.js
import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import gsap from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";

gsap.registerPlugin(ScrollTrigger);
const loader = new GLTFLoader();
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;

function makeScene(el) {
  const hero = el.dataset.glb === "warehouse";
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio || 1, hero ? 1.75 : 1.35));
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.12;
  renderer.domElement.className = "glb-canvas";
  renderer.domElement.setAttribute("aria-hidden", "true");
  el.appendChild(renderer.domElement);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(hero ? 36 : 38, 1, 0.1, 100);
  scene.add(new THREE.HemisphereLight(0xdff6f2, 0x10283f, 1.15));
  const key = new THREE.DirectionalLight(0xffffff, 2.4);
  key.position.set(4, 6, 6); scene.add(key);
  const rim = new THREE.DirectionalLight(0x2dd4bf, 1.1);
  rim.position.set(-5, 3, -4); scene.add(rim);
  const fill = new THREE.DirectionalLight(0xbfd9ff, 0.55);
  fill.position.set(-3, 1, 5); scene.add(fill);

  const pivot = new THREE.Group(); scene.add(pivot);
  const state = { el, renderer, scene, camera, pivot, hero, loaded: false,
                  visible: false, yaw: hero ? -0.42 : -0.35, targetYaw: hero ? -0.42 : -0.35,
                  pitch: 0.06, raf: null, baseY: 0 };

  function resize() {
    const w = el.clientWidth || 300, h = el.clientHeight || 200;
    renderer.setSize(w, h, false);
    camera.aspect = w / h; camera.updateProjectionMatrix();
    if (state.loaded) frame();
  }
  function frame() {
    pivot.rotation.set(0, 0, 0); pivot.position.set(0, 0, 0);
    const box = new THREE.Box3().setFromObject(pivot);
    const size = box.getSize(new THREE.Vector3());
    const centre = box.getCenter(new THREE.Vector3());
    pivot.position.set(-centre.x, -centre.y, -centre.z);
    state.baseY = pivot.position.y;
    const fitH = size.y / (2 * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)));
    const fitW = size.x / (2 * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) * camera.aspect);
    camera.position.set(0, size.y * 0.1, Math.max(fitH, fitW) * (hero ? 1.28 : 1.14) + size.z * 0.7);
    camera.lookAt(0, 0, 0);
  }
  state.resize = resize; state.frame = frame;

  let last = performance.now();
  function loop(now) {
    state.raf = null;
    if (!state.visible || document.hidden) return;
    const dt = Math.min((now - last) / 1000, 0.05); last = now;
    if (!reduceMotion) {
      if (!state.hovering) state.targetYaw = (hero ? -0.42 : -0.35) + Math.sin(now / (hero ? 2600 : 2100)) * 0.38;
      const k = 1 - Math.exp(-6 * dt);
      state.yaw += (state.targetYaw - state.yaw) * k;
      pivot.position.y = state.baseY + Math.sin(now / 1400) * (hero ? 0.045 : 0.03);
    }
    pivot.rotation.set(state.pitch, state.yaw, 0);
    renderer.render(scene, camera);
    state.raf = requestAnimationFrame(loop);
  }
  state.kick = () => {
    if (!state.raf && state.loaded && state.visible) {
      last = performance.now(); state.raf = requestAnimationFrame(loop);
    }
  };
  state.renderOnce = () => {
    pivot.rotation.set(state.pitch, state.yaw, 0);
    renderer.render(scene, camera);
  };

  // Hover turntable (MengTo 3d-feature-objects technique, own code):
  // pointer x maps to bounded yaw, damped; leave eases back to slow spin.
  el.addEventListener("pointermove", (e) => {
    if (e.pointerType === "touch" || reduceMotion) return;
    const r = el.getBoundingClientRect();
    const nx = ((e.clientX - r.left) / r.width) * 2 - 1;
    const ny = ((e.clientY - r.top) / r.height) * 2 - 1;
    state.hovering = true;
    state.targetYaw = (hero ? -0.42 : -0.35) + nx * 0.65;
    gsap.to(state, { pitch: 0.06 - ny * 0.12, duration: 0.5, overwrite: "auto" });
    state.kick();
  });
  el.addEventListener("pointerleave", () => {
    state.hovering = false;
    gsap.to(state, { pitch: 0.06, duration: 0.6, overwrite: "auto" });
    state.kick();
  });
  new ResizeObserver(() => { resize(); if (state.loaded && !state.visible) state.renderOnce(); })
    .observe(el);
  resize();
  return state;
}

export function initGLB() {
  const els = [...document.querySelectorAll("[data-glb]")];
  if (!els.length) return;
  const states = new Map();
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      const el = e.target;
      if (e.isIntersecting && !states.has(el)) {
        const st = makeScene(el); states.set(el, st); st.visible = true;
        loader.load(`/models/${el.dataset.glb}.glb?v=1`, (gltf) => {
          st.pivot.add(gltf.scene); st.loaded = true;
          el.classList.add("glb-on");
          st.resize(); st.frame(); st.renderOnce(); st.kick();
          if (!reduceMotion) {
            gsap.from(st.pivot.scale, { x: 0.86, y: 0.86, z: 0.86, duration: 0.9,
              ease: "power3.out", onUpdate: () => st.renderOnce() });
          }
          document.documentElement.dataset.glbLoaded =
            String(Number(document.documentElement.dataset.glbLoaded || 0) + 1);
        }, undefined, () => { /* fallback SVG/CSS stays visible */ });
      } else if (states.has(el)) {
        const st = states.get(el);
        st.visible = e.isIntersecting;
        if (st.visible) st.kick();
      }
    }
  }, { rootMargin: "240px 0px", threshold: 0.05 });
  els.forEach((el) => io.observe(el));
  document.addEventListener("visibilitychange", () => {
    states.forEach((st) => st.kick());
  });
  // GSAP scroll entrance for feature cards carrying GLB visuals.
  if (!reduceMotion) {
    document.querySelectorAll(".feat-visual[data-glb]").forEach((el) => {
      gsap.from(el, { y: 18, opacity: 0.35, duration: 0.7, ease: "power2.out",
        scrollTrigger: { trigger: el, start: "top 92%", once: true } });
    });
  }
}
