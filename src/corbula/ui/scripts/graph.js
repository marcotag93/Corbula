// Corbula — constellation graph: glow spheres + curved links.
// Self-contained canvas render + physics; fed {nodes, links} and an onOpen
// callback. Repulsion is exact O(n^2) for small graphs and switches to a
// uniform spatial grid above GRID_THRESHOLD so large libraries stay smooth.

const CONFIG = {
  charge: 6200,
  linkDist: 42,
  springK: 0.02,
  centerK: 0.003,
  damping: 0.9,
  linkAlpha: 0.18,
  curve: 0.18,
  labelFont: "600 12px Manrope, sans-serif",
};

// Above this node count the O(n^2) repulsion is replaced by a spatial-grid pass, to handle constraints and cpu usage.
// The 1/d^2 charge is negligible past REPULSE_CUTOFF, so dropping far pairs keeps
// the layout faithful while making the pass ~O(n).
const GRID_THRESHOLD = 200;
const REPULSE_CUTOFF = 600;
const ALPHA_MIN = 0.005;
const VEL_EPS = 0.05;
const LABEL_EPS = 0.01;

const ACCENT = "#41d3da";
const DEFAULT_NODE_COLOR = "#41d3da";
export const ZOOM_MIN = 0.3;
export const ZOOM_MAX = 3;
const lerp = (a, b, t) => a + (b - a) * t;
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function hexToRgb(hex) {
  const h = hex.replace("#", "");
  const n = parseInt(h.length === 3 ? h.split("").map((c) => c + c).join("") : h, 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

function rgba(hex, a) {
  const [r, g, b] = hexToRgb(hex);
  return `rgba(${r},${g},${b},${a})`;
}

export class CorbulaGraph {
  constructor(canvas, opts) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.onOpen = opts.onOpen || (() => {});
    this.onMove = opts.onMove || (() => {});
    this.onZoom = opts.onZoom || (() => {});
    this.raw = opts.data;
    this.positions = opts.positions || {};
    this.tooltip = opts.tooltip || null;
    this.zoom = clamp(opts.zoom || 1, ZOOM_MIN, ZOOM_MAX);
    this.onPan = opts.onPan || (() => {});
    this.panX = (opts.pan && opts.pan.x) || 0;
    this.panY = (opts.pan && opts.pan.y) || 0;
    this.panning = null;
    this.dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.W = 0;
    this.H = 0;
    this.hover = null;
    this.dragging = null;
    this.down = null;
    this.moved = false;
    this.alpha = 1; // simulation temperature
    this._raf = null;
    this._ready = false;
    this._destroyed = false;
    this._loop = this._loop.bind(this);

    this._build();
    this._bind();
    this.resize();
    this._settle(160); // pre-settle so the first paint is organized, not a ring
    if (this.W > 0 && this.H > 0) this._draw();
    this._ready = true;
    this._wake();
  }

  // ---- build node/link working set ----------------------------------
  _build() {
    const nodes = this.raw.nodes.map((n) => ({ ...n }));
    const byId = {};
    nodes.forEach((n) => (byId[n.id] = n));

    // radius from bytes (area-ish via sqrt), 15..42
    const bs = nodes.map((n) => Math.sqrt(Math.max(n.bytes, 1)));
    const bMin = Math.min(...bs);
    const bMax = Math.max(...bs);
    nodes.forEach((n, i) => {
      n._i = i; // stable index so the grid pass applies each pair once
      const t = bMax === bMin ? 0.5 : (bs[i] - bMin) / (bMax - bMin);
      n.r = lerp(15, 42, t);
      n.big = t > 0.42; // big nodes keep labels always-on
      n.la = n.big ? 1 : 0; // current label alpha
      const a = (i / nodes.length) * Math.PI * 2;
      n.x = Math.cos(a) * 220 + (Math.random() - 0.5) * 40;
      n.y = Math.sin(a) * 160 + (Math.random() - 0.5) * 40;
      n.vx = 0;
      n.vy = 0;
      // Restore a user-placed sphere, pinned so physics leaves it put.
      const saved = this.positions[n.id];
      if (saved) {
        n.x = saved.x;
        n.y = saved.y;
        n.fixed = true;
        n.pinned = true;
      }
    });

    const links = this.raw.links
      .filter((l) => byId[l.source] && byId[l.target])
      .map((l) => ({ source: byId[l.source], target: byId[l.target], kind: l.kind }));

    const adj = {};
    nodes.forEach((n) => (adj[n.id] = new Set()));
    links.forEach((l) => {
      adj[l.source.id].add(l.target.id);
      adj[l.target.id].add(l.source.id);
    });

    this.nodes = nodes;
    this.links = links;
    this.byId = byId;
    this.adj = adj;
    this.alpha = 1;
  }

  _settle(steps) {
    for (let i = 0; i < steps; i++) this._tick();
  }

  // ---- sizing --------------------------------------------------------
  resize() {
    if (this._destroyed) return;
    const rect = this.canvas.getBoundingClientRect();
    const w = rect.width;
    const h = rect.height;
    if (w <= 0 || h <= 0) {
      this.W = w;
      this.H = h;
      this._pause();
      return;
    }
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const cw = Math.round(w * dpr);
    const ch = Math.round(h * dpr);
    if (
      w === this.W &&
      h === this.H &&
      dpr === this.dpr &&
      this.canvas.width === cw &&
      this.canvas.height === ch
    ) {
      return;
    }
    this.dpr = dpr;
    this.W = w;
    this.H = h;
    this.canvas.width = cw;
    this.canvas.height = ch;
    this.ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    if (this.hover) this._tip(this.hover);
    this._wake();
  }

  // ---- events --------------------------------------------------------
  _bind() {
    const c = this.canvas;
    this._ro = new ResizeObserver(() => this.resize());
    this._ro.observe(c);
    this._onMove = (e) => this._move(e);
    this._onDown = (e) => this._mdown(e);
    this._onUp = () => this._mup();
    this._onWheel = (e) => this._wheel(e);
    // Right-click pans (and must not raise the native menu) — scoped to the
    // canvas so the sidebar's right-click menus are unaffected.
    this._onCtx = (e) => e.preventDefault();
    this._onLeave = () => {
      if (!this.dragging && !this.panning) {
        const hadHover = this.hover !== null;
        this.hover = null;
        this._tip(null);
        this._cursor("default");
        if (hadHover) this._wake();
      }
    };
    this._onVisibility = () => {
      if (document.hidden) this._pause();
      else this._wake();
    };
    c.addEventListener("mousemove", this._onMove);
    c.addEventListener("mousedown", this._onDown);
    window.addEventListener("mouseup", this._onUp);
    c.addEventListener("mouseleave", this._onLeave);
    c.addEventListener("wheel", this._onWheel, { passive: false });
    c.addEventListener("contextmenu", this._onCtx);
    document.addEventListener?.("visibilitychange", this._onVisibility);
  }

  // Smooth multiplicative zoom on the mouse wheel; reports the new level so the
  // status-bar slider can stay in sync.
  _wheel(e) {
    e.preventDefault();
    this.setZoom(this.zoom * Math.exp(-e.deltaY * 0.0015));
    this.onZoom(this.zoom);
  }

  setZoom(z) {
    const next = clamp(z, ZOOM_MIN, ZOOM_MAX);
    if (next === this.zoom) return;
    this.zoom = next;
    if (this.hover) this._tip(this.hover);
    this._wake();
  }

  _pos(e) {
    const r = this.canvas.getBoundingClientRect();
    return {
      x: (e.clientX - r.left - this.W / 2 - this.panX) / this.zoom,
      y: (e.clientY - r.top - this.H / 2 - this.panY) / this.zoom,
    };
  }

  _hit(p) {
    for (let i = this.nodes.length - 1; i >= 0; i--) {
      const n = this.nodes[i];
      if ((p.x - n.x) ** 2 + (p.y - n.y) ** 2 <= (n.r + 4) ** 2) return n;
    }
    return null;
  }

  _cursor(c) {
    this.canvas.style.cursor = c;
  }

  // Connected group of a node: itself + everything reachable through links
  // (folder ⇄ subfolders ⇄ bound channels). Freed during a drag so the springs
  // pull the cluster along the grabbed sphere fluidly.
  _component(startId) {
    const seen = new Set([startId]);
    const queue = [startId];
    while (queue.length) {
      const id = queue.shift();
      for (const nb of this.adj[id]) {
        if (!seen.has(nb)) {
          seen.add(nb);
          queue.push(nb);
        }
      }
    }
    return seen;
  }

  _move(e) {
    if (this.panning) {
      // Pan is a screen-space offset (independent of zoom).
      this.panX += e.clientX - this.panning.x;
      this.panY += e.clientY - this.panning.y;
      this.panning.x = e.clientX;
      this.panning.y = e.clientY;
      if (this.hover) this._tip(this.hover);
      this._wake();
      return;
    }
    const p = this._pos(e);
    if (this.dragging) {
      // Pin the grabbed sphere to the cursor; the springs drag its freed
      // cluster along, so the motion stays fluid instead of rigid.
      const h = this.dragging;
      h.x = p.x + this.grabDx;
      h.y = p.y + this.grabDy;
      h.vx = 0;
      h.vy = 0;
      this.alpha = Math.max(this.alpha, 0.6); // keep physics lively while dragging
      if (Math.hypot(p.x - this.down.x, p.y - this.down.y) > 4) this.moved = true;
      this._wake();
      return;
    }
    const h = this._hit(p);
    if (h !== this.hover) {
      this.hover = h;
      this._tip(h);
      this._wake();
    }
    this._cursor(h ? "pointer" : "default");
  }

  _mdown(e) {
    if (e.button === 2) {
      // Right button → pan the whole graph.
      e.preventDefault();
      this.panning = { x: e.clientX, y: e.clientY };
      this._cursor("grabbing");
      this._wake();
      return;
    }
    if (e.button !== 0) return;
    const p = this._pos(e);
    const h = this._hit(p);
    if (!h) return;
    this.dragging = h;
    this.down = p;
    this.moved = false;
    // Keep the grab point on the sphere stable as the cursor moves.
    this.grabDx = h.x - p.x;
    this.grabDy = h.y - p.y;
    // Free the grabbed sphere's connected cluster so the springs can pull it
    // along; the grabbed sphere itself is pinned to the cursor in _move.
    this.dragGroup = this._component(h.id);
    for (const id of this.dragGroup) {
      const n = this.byId[id];
      n._wasFixed = !!n.fixed;
      n.fixed = false;
    }
    h.fixed = true;
    this.reheat();
    this._cursor("grabbing");
  }

  _mup() {
    if (this.panning) {
      this.panning = null;
      this.onPan(this.panX, this.panY);
      this._cursor(this.hover ? "pointer" : "default");
      this._wake();
      return;
    }
    if (!this.dragging) return;
    const h = this.dragging;
    const group = this.dragGroup;
    if (this.moved) {
      for (const id of group) {
        const n = this.byId[id];
        if (n === h) {
          // The grabbed sphere stays pinned where dropped and is persisted.
          n.pinned = true;
          n.fixed = true;
          this.onMove(n.id, n.x, n.y);
        } else {
          // Pinned cluster members re-anchor at their new spot; floating ones
          // stay free to settle around them.
          n.fixed = !!n.pinned;
          if (n.pinned) this.onMove(n.id, n.x, n.y);
        }
      }
    } else {
      for (const id of group) {
        const n = this.byId[id];
        n.fixed = !!n._wasFixed;
      }
      this.onOpen(h);
    }
    this.dragging = null;
    this.down = null;
    this.dragGroup = null;
    this._cursor(this.hover ? "pointer" : "default");
    this._wake();
  }

  _tip(n) {
    const t = this.tooltip;
    if (!t) return;
    if (!n) {
      t.style.opacity = 0;
      return;
    }
    const meta = [];
    if (n.count != null) meta.push(`${n.count} item${n.count === 1 ? "" : "s"}`);
    if (n.sizeLabel) meta.push(n.sizeLabel);
    meta.push(n.type);
    // textContent, not innerHTML: labels are user/Telegram-supplied, so building
    // the markup by string would let a crafted name inject HTML.
    const label = document.createElement("b");
    label.textContent = n.label;
    const sub = document.createElement("span");
    sub.textContent = meta.join(" · ");
    t.replaceChildren(label, sub);
    t.style.left = n.x * this.zoom + this.W / 2 + this.panX + "px";
    t.style.top = (n.y - n.r) * this.zoom + this.H / 2 + this.panY - 14 + "px";
    t.style.opacity = 1;
  }

  // ---- physics -------------------------------------------------------
  // Symmetric repulsion + collision shove between one pair. ``maxD2`` (grid
  // path) skips far pairs whose 1/d^2 charge is negligible.
  _applyPair(A, B, maxD2) {
    const dx = A.x - B.x;
    const dy = A.y - B.y;
    const d2 = dx * dx + dy * dy || 0.01;
    if (maxD2 && d2 > maxD2) return;
    const minD = A.r + B.r + 6;
    let f = CONFIG.charge / d2;
    const d = Math.sqrt(d2);
    if (d < minD) f += (minD - d) * 0.4; // collision shove when overlapping
    const fx = (dx / d) * f;
    const fy = (dy / d) * f;
    A.vx += fx;
    A.vy += fy;
    B.vx -= fx;
    B.vy -= fy;
  }

  _repulse() {
    const ns = this.nodes;
    if (ns.length <= GRID_THRESHOLD) {
      for (let i = 0; i < ns.length; i++) {
        for (let j = i + 1; j < ns.length; j++) this._applyPair(ns[i], ns[j]);
      }
      return;
    }
    // Bucket nodes into REPULSE_CUTOFF-sized cells; two nodes within the cutoff
    // share a cell or touch a neighbour, so scanning the 3x3 block around each
    // node finds every meaningful pair in ~O(n).
    const cell = REPULSE_CUTOFF;
    const grid = new Map();
    for (const n of ns) {
      n._cx = Math.floor(n.x / cell);
      n._cy = Math.floor(n.y / cell);
      const key = n._cx + "," + n._cy;
      let bucket = grid.get(key);
      if (!bucket) grid.set(key, (bucket = []));
      bucket.push(n);
    }
    const cut2 = REPULSE_CUTOFF * REPULSE_CUTOFF;
    for (const n of ns) {
      for (let gx = n._cx - 1; gx <= n._cx + 1; gx++) {
        for (let gy = n._cy - 1; gy <= n._cy + 1; gy++) {
          const bucket = grid.get(gx + "," + gy);
          if (!bucket) continue;
          for (const m of bucket) {
            if (m._i > n._i) this._applyPair(n, m, cut2); // each pair once
          }
        }
      }
    }
  }

  _tick() {
    const ns = this.nodes;
    const a = this.alpha;
    if (a > 0) {
      this._repulse();
      // springs (links)
      for (const l of this.links) {
        const A = l.source;
        const B = l.target;
        const dx = B.x - A.x;
        const dy = B.y - A.y;
        const d = Math.hypot(dx, dy) || 0.01;
        const rest = A.r + B.r + CONFIG.linkDist;
        const f = (d - rest) * CONFIG.springK;
        const fx = (dx / d) * f;
        const fy = (dy / d) * f;
        A.vx += fx;
        A.vy += fy;
        B.vx -= fx;
        B.vy -= fy;
      }
    }
    let maxSpeed = 0;
    // centering + integrate
    for (const n of ns) {
      if (n.fixed) {
        n.vx = 0;
        n.vy = 0;
        continue;
      }
      if (a > 0) {
        n.vx += -n.x * CONFIG.centerK;
        n.vy += -n.y * CONFIG.centerK;
      }
      n.vx *= CONFIG.damping;
      n.vy *= CONFIG.damping;
      n.vx = clamp(n.vx, -90, 90);
      n.vy = clamp(n.vy, -90, 90);
      const speed = Math.max(Math.abs(n.vx), Math.abs(n.vy));
      if (a === 0 && speed < VEL_EPS) {
        n.vx = 0;
        n.vy = 0;
        continue;
      }
      n.x += n.vx * clamp(a + 0.25, 0.3, 1.2);
      n.y += n.vy * clamp(a + 0.25, 0.3, 1.2);
      if (!isFinite(n.x)) {
        n.x = 0;
        n.vx = 0;
      }
      if (!isFinite(n.y)) {
        n.y = 0;
        n.vy = 0;
      }
      if (speed > maxSpeed) maxSpeed = speed;
    }
    if (a > 0) {
      this.alpha *= 0.985;
      if (this.alpha < ALPHA_MIN) this.alpha = 0;
    }
    return maxSpeed >= VEL_EPS;
  }

  // ---- render --------------------------------------------------------
  _canRun() {
    return this._ready && !this._destroyed && !document.hidden && this.W > 0 && this.H > 0;
  }

  _wake() {
    if (this._raf !== null || !this._canRun()) return;
    this._raf = requestAnimationFrame(this._loop);
  }

  _pause() {
    if (this._raf !== null) {
      cancelAnimationFrame(this._raf);
      this._raf = null;
    }
  }

  _loop() {
    this._raf = null;
    if (!this._canRun()) return;
    const moving = this._tick();
    const labelsMoving = this._draw();
    if (this.alpha > 0 || moving || labelsMoving) {
      this._raf = requestAnimationFrame(this._loop);
    }
  }

  _draw() {
    const ctx = this.ctx;
    const W = this.W;
    const H = this.H;
    ctx.clearRect(0, 0, W, H);
    this._bg(ctx, W, H);

    ctx.save();
    ctx.translate(W / 2 + this.panX, H / 2 + this.panY);
    ctx.scale(this.zoom, this.zoom);

    const hv = this.hover;
    const lit = (id) => !hv || id === hv.id || this.adj[hv.id].has(id);

    // links
    ctx.lineCap = "round";
    for (const l of this.links) {
      const on = !hv || (lit(l.source.id) && lit(l.target.id) && (l.source.id === hv.id || l.target.id === hv.id));
      const base = CONFIG.linkAlpha;
      const al = hv ? (on ? base * 2.4 : base * 0.28) : base;
      const col = l.kind === "bind" ? ACCENT : "#97989c";
      ctx.strokeStyle = rgba(col, al);
      ctx.lineWidth = on && hv ? 1.7 : 1.1;
      ctx.beginPath();
      ctx.moveTo(l.source.x, l.source.y);
      const mx = (l.source.x + l.target.x) / 2;
      const my = (l.source.y + l.target.y) / 2;
      const nx = -(l.target.y - l.source.y);
      const ny = l.target.x - l.source.x;
      const nl = Math.hypot(nx, ny) || 1;
      ctx.quadraticCurveTo(
        mx + (nx / nl) * 22 * CONFIG.curve,
        my + (ny / nl) * 22 * CONFIG.curve,
        l.target.x,
        l.target.y,
      );
      ctx.stroke();
    }

    // nodes
    for (const n of this.nodes) {
      const dim = hv && !lit(n.id);
      const col = n.color || DEFAULT_NODE_COLOR;
      ctx.globalAlpha = dim ? 0.32 : 1;
      this._glow(ctx, n, col, hv && n.id === hv.id);
      ctx.globalAlpha = 1;
    }

    // labels
    let labelsMoving = false;
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (const n of this.nodes) {
      const near = !hv || n.id === hv.id || this.adj[hv.id].has(n.id);
      const target = n.big || (hv && near) ? 1 : 0;
      const diff = target - n.la;
      if (Math.abs(diff) < LABEL_EPS) {
        n.la = target;
      } else {
        n.la += diff * 0.18;
        labelsMoving = true;
      }
      if (n.la < 0.03) continue;
      const dim = hv && !near;
      ctx.font = CONFIG.labelFont;
      ctx.globalAlpha = n.la * (dim ? 0.35 : 1);
      ctx.lineWidth = 3;
      ctx.strokeStyle = "rgba(24,24,26,.92)";
      ctx.strokeText(n.label, n.x, n.y + n.r + 7);
      ctx.fillStyle = hv && n.id === hv.id ? "#fff" : "#d4d5d8";
      ctx.fillText(n.label, n.x, n.y + n.r + 7);
      ctx.globalAlpha = 1;
    }
    ctx.restore();
    return labelsMoving;
  }

  _glow(ctx, n, col, focus) {
    const g = ctx.createRadialGradient(n.x, n.y, 1, n.x, n.y, n.r);
    g.addColorStop(0, rgba(col, 0.85));
    g.addColorStop(0.7, rgba(col, 0.55));
    g.addColorStop(1, rgba(col, 0.12));
    ctx.shadowColor = rgba(col, focus ? 0.9 : 0.5);
    ctx.shadowBlur = focus ? 26 : 14;
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    ctx.fill();
    ctx.shadowBlur = 0;
    // inner core highlight
    ctx.fillStyle = rgba("#ffffff", 0.32);
    ctx.beginPath();
    ctx.arc(n.x - n.r * 0.22, n.y - n.r * 0.22, n.r * 0.26, 0, Math.PI * 2);
    ctx.fill();
    if (focus) {
      ctx.strokeStyle = rgba("#ffffff", 0.5);
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r + 3, 0, Math.PI * 2);
      ctx.stroke();
    }
  }

  _bg(ctx, W, H) {
    const g = ctx.createRadialGradient(W / 2, H / 2, 30, W / 2, H / 2, Math.max(W, H) * 0.7);
    g.addColorStop(0, "rgba(65,211,218,.02)");
    g.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, W, H);
  }

  reheat() {
    this.alpha = 1;
    this._wake();
  }

  destroy() {
    this._destroyed = true;
    this._pause();
    if (this._ro) this._ro.disconnect();
    this.canvas.removeEventListener("mousemove", this._onMove);
    this.canvas.removeEventListener("mousedown", this._onDown);
    window.removeEventListener("mouseup", this._onUp);
    this.canvas.removeEventListener("mouseleave", this._onLeave);
    this.canvas.removeEventListener("wheel", this._onWheel);
    this.canvas.removeEventListener("contextmenu", this._onCtx);
    document.removeEventListener?.("visibilitychange", this._onVisibility);
  }
}
