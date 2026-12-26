import { register } from "node:module";

let registered = false;

export function registerUiLoader() {
  if (registered) return;
  register("./_loader.mjs", import.meta.url);
  registered = true;
}

class FakeStyle {
  setProperty(name, value) {
    this[String(name)] = String(value);
  }
  getPropertyValue(name) {
    return this[String(name)] ?? "";
  }
  removeProperty(name) {
    delete this[String(name)];
  }
}

function dataAttrToDatasetKey(attr) {
  return attr.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

function matchesSimpleSelector(el, part) {
  let rest = part.trim();
  if (!rest) return false;
  const tagMatch = rest.match(/^[a-zA-Z][a-zA-Z0-9-]*/);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  const tokenRe = /#([a-zA-Z0-9_-]+)|\.([a-zA-Z0-9_-]+)|\[([^\]=]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g;
  let consumed = 0;
  for (const m of rest.matchAll(tokenRe)) {
    if (m.index !== consumed) return false;
    consumed += m[0].length;
    if (m[1]) {
      if (el.id !== m[1]) return false;
    } else if (m[2]) {
      const hasCls =
        el.classList.contains(m[2]) ||
        String(el.className || "")
          .split(/\s+/)
          .includes(m[2]);
      if (!hasCls) return false;
    } else if (m[3]) {
      const attr = m[3].trim();
      const expected = m[4] ?? m[5] ?? m[6];
      let has = el.hasAttribute(attr);
      let actual = has ? el.getAttribute(attr) : undefined;
      if (!has && attr.startsWith("data-")) {
        const key = dataAttrToDatasetKey(attr);
        if (key in el.dataset) {
          has = true;
          actual = String(el.dataset[key]);
        }
      }
      if (!has) return false;
      if (expected !== undefined && actual !== expected) return false;
    }
  }
  return consumed === rest.length;
}

class FakeElement {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.id = "";
    this.className = "";
    this.textContent = "";
    this.innerHTML = "";
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.dataset = {};
    this.style = new FakeStyle();
    this.children = [];
    this.parentElement = null;
    this._attrs = new Map();
    this.listeners = new Map();
    this.classList = {
      _set: new Set(),
      add: (...cls) => cls.forEach((c) => this.classList._set.add(c)),
      remove: (...cls) => cls.forEach((c) => this.classList._set.delete(c)),
      toggle: (c, force) => {
        if (force === undefined) {
          if (this.classList._set.has(c)) this.classList._set.delete(c);
          else this.classList._set.add(c);
        } else if (force) {
          this.classList._set.add(c);
        } else {
          this.classList._set.delete(c);
        }
      },
      contains: (c) => this.classList._set.has(c),
    };
  }

  setAttribute(name, value = "") {
    const key = String(name);
    const str = String(value);
    this._attrs.set(key, str);
    if (key === "id") this.id = str;
    if (key.startsWith("data-")) this.dataset[dataAttrToDatasetKey(key)] = str;
  }
  getAttribute(name) {
    const key = String(name);
    if (this._attrs.has(key)) return this._attrs.get(key);
    if (key === "id" && this.id) return this.id;
    return "";
  }
  hasAttribute(name) {
    const key = String(name);
    return this._attrs.has(key) || (key === "id" && Boolean(this.id));
  }
  removeAttribute(name) {
    const key = String(name);
    this._attrs.delete(key);
    if (key === "id") this.id = "";
    if (key.startsWith("data-")) delete this.dataset[dataAttrToDatasetKey(key)];
  }
  appendChild(child) {
    if (child && typeof child === "object" && "parentElement" in child) {
      child.parentElement = this;
    }
    this.children.push(child);
    return child;
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node && typeof node === "object" && "parentElement" in node) {
        node.parentElement = this;
      }
      this.children.push(node);
    }
  }
  replaceChildren(...nodes) {
    for (const prev of this.children) {
      if (prev && typeof prev === "object" && prev.parentElement === this) {
        prev.parentElement = null;
      }
    }
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (this.parentElement) {
      const idx = this.parentElement.children.indexOf(this);
      if (idx >= 0) this.parentElement.children.splice(idx, 1);
      this.parentElement = null;
    }
  }
  matches(selector) {
    return String(selector)
      .split(",")
      .some((part) => matchesSimpleSelector(this, part));
  }
  closest(selector) {
    let cur = this;
    while (cur) {
      if (typeof cur.matches === "function" && cur.matches(selector)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  contains(node) {
    let cur = node;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentElement || null;
    }
    return false;
  }
  focus() {}
  select() {}
  querySelector() {
    return null;
  }
  querySelectorAll() {
    return [];
  }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    this.listeners.set(
      type,
      list.filter((f) => f !== fn),
    );
  }
  canPlayType() {
    return "";
  }
}

export function installMinimalDom() {
  const elements = new Map();
  const getEl = (sel) => {
    if (!elements.has(sel)) {
      const el = new FakeElement("div");
      if (/^#[a-zA-Z0-9_-]+$/.test(sel)) el.id = sel.slice(1);
      elements.set(sel, el);
    }
    return elements.get(sel);
  };
  const dispatched = [];
  const winListeners = new Map();
  const docListeners = new Map();
  const documentElement = new FakeElement("html");

  globalThis.document = {
    hidden: false,
    documentElement,
    querySelector: (sel) => {
      if (sel === 'meta[name="corbula-token"]') {
        return { getAttribute: () => "test-csrf-token" };
      }
      return getEl(sel);
    },
    querySelectorAll: () => [],
    createElement: (tag) => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createDocumentFragment: () => new FakeElement("fragment"),
    addEventListener: (type, fn) => {
      const list = docListeners.get(type) || [];
      list.push(fn);
      docListeners.set(type, list);
    },
    removeEventListener: (type, fn) => {
      const list = docListeners.get(type) || [];
      docListeners.set(
        type,
        list.filter((f) => f !== fn),
      );
    },
  };
  globalThis.window = {
    devicePixelRatio: 1,
    innerWidth: 1200,
    innerHeight: 800,
    dispatchEvent: (ev) => dispatched.push(ev),
    addEventListener: (type, fn) => {
      const list = winListeners.get(type) || [];
      list.push(fn);
      winListeners.set(type, list);
    },
    removeEventListener: (type, fn) => {
      const list = winListeners.get(type) || [];
      winListeners.set(
        type,
        list.filter((f) => f !== fn),
      );
    },
  };
  if (typeof globalThis.CustomEvent === "undefined") {
    globalThis.CustomEvent = class CustomEvent {
      constructor(type, init = {}) {
        this.type = type;
        this.detail = init.detail;
      }
    };
  }
  return { elements, dispatched, winListeners, docListeners, FakeElement };
}
