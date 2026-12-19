/* Offline Mermaid + sanitized SVG diagrams for Chat and Ask. No network fetches. */
(function (root) {
  const ALLOWED_TAGS = new Set([
    "svg", "g", "defs", "symbol", "use", "title", "desc", "path", "rect", "circle",
    "ellipse", "line", "polyline", "polygon", "text", "tspan", "textpath", "marker",
    "lineargradient", "radialgradient", "stop", "clippath", "mask", "pattern",
    "filter", "fegaussianblur", "feoffset", "feblend", "fecolormatrix", "fecomposite",
    "feflood", "femerge", "femergenode", "femorphology", "fedisplacementmap",
    "feturbulence", "fetile", "style", "switch"
  ]);
  const DROP_TAGS = new Set([
    "script", "iframe", "object", "embed", "foreignobject", "link", "meta",
    "animate", "animatetransform", "animatemotion", "set", "handler", "listener"
  ]);
  const URL_ATTRS = new Set(["href", "xlink:href", "src", "poster", "cite"]);
  const ALLOWED_ATTRS = new Set([
    "id", "class", "style", "transform", "viewbox", "width", "height", "x", "y",
    "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "dx", "dy", "d", "points",
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity",
    "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
    "stroke-miterlimit", "opacity", "clip-path", "clip-rule", "mask", "filter",
    "marker-start", "marker-mid", "marker-end", "markerwidth", "markerheight",
    "markerunits", "orient", "refx", "refy", "preserveaspectratio", "gradientunits",
    "gradienttransform", "spreadmethod", "offset", "stop-color", "stop-opacity",
    "fx", "fy", "fr", "patternunits", "patterncontentunits", "patterntransform",
    "maskunits", "maskcontentunits", "filterunits", "primitiveunits", "stddeviation",
    "in", "in2", "result", "values", "type", "mode", "operator", "k1", "k2", "k3",
    "k4", "flood-color", "flood-opacity", "font-family", "font-size", "font-weight",
    "font-style", "text-anchor", "dominant-baseline", "alignment-baseline",
    "letter-spacing", "word-spacing", "text-decoration", "writing-mode",
    "xmlns", "xmlns:xlink", "xml:space", "role", "aria-label", "aria-hidden",
    "aria-roledescription", "focusable", "tabindex", "overflow", "display",
    "visibility", "color", "paint-order", "vector-effect", "shape-rendering",
    "text-rendering", "pointer-events", "cursor", "version", "baseprofile",
    "href", "xlink:href"
  ]);

  const mermaidCache = new Map();
  let mermaidReady = false;
  let mermaidSeq = 0;

  function compactUrl(value) {
    return String(value || "").replace(/[\u0000-\u001F\u007F\s]+/g, "").toLowerCase();
  }

  function badUrl(value) {
    const s = compactUrl(value);
    if (!s) return false;
    if (s.startsWith("#")) return false;
    if (/^(javascript|vbscript|data):/.test(s)) return true;
    if (/^https?:/.test(s) || s.startsWith("//")) return true;
    return false;
  }

  function sanitizeCss(css) {
    let text = String(css || "");
    if (/expression|javascript:|vbscript:|@import|-moz-binding|behavior\s*:/i.test(text)) return "";
    text = text.replace(/url\s*\(\s*(['"]?)(.*?)\1\s*\)/gi, (m, _q, u) => (badUrl(u) ? "none" : m));
    if (/https?:/i.test(text) && /url\s*\(/i.test(text)) return "";
    return text;
  }

  function allowedAttr(name) {
    const n = name.toLowerCase();
    if (n.startsWith("on")) return false;
    if (n.startsWith("xmlns:")) return n === "xmlns:xlink";
    if (ALLOWED_ATTRS.has(n)) return true;
    if (n.startsWith("aria-")) return true;
    return false;
  }

  function sanitizeElement(el) {
    const kids = Array.from(el.childNodes);
    for (const child of kids) {
      if (child.nodeType === 1) {
        const tag = child.tagName.toLowerCase();
        if (DROP_TAGS.has(tag) || !ALLOWED_TAGS.has(tag)) {
          child.remove();
          continue;
        }
        sanitizeElement(child);
      } else if (child.nodeType === 8) {
        child.remove();
      }
    }
    if (el.tagName && el.tagName.toLowerCase() === "style") {
      el.textContent = sanitizeCss(el.textContent || "");
    }
    for (const attr of Array.from(el.attributes || [])) {
      const name = attr.name;
      const value = attr.value;
      if (!allowedAttr(name)) {
        el.removeAttribute(name);
        continue;
      }
      const lower = name.toLowerCase();
      if (URL_ATTRS.has(lower)) {
        const compact = compactUrl(value);
        if (badUrl(value) || (compact && !compact.startsWith("#"))) {
          el.removeAttribute(name);
        }
        continue;
      }
      if (lower === "style") {
        const clean = sanitizeCss(value);
        if (clean) el.setAttribute(name, clean);
        else el.removeAttribute(name);
        continue;
      }
      if (/javascript:|vbscript:|data:/i.test(value) && URL_ATTRS.has(lower)) {
        el.removeAttribute(name);
      }
    }
  }

  function extractSvg(raw) {
    const text = String(raw || "").trim();
    const start = text.search(/<svg[\s>]/i);
    const end = text.toLowerCase().lastIndexOf("</svg>");
    if (start < 0 || end < start) return "";
    return text.slice(start, end + 6);
  }

  function sanitizeSvg(raw) {
    const svgText = extractSvg(raw);
    if (!svgText) return null;
    const wrapped = svgText.replace(/^\s*<\?xml[^>]*>/i, "");
    let svg = null;
    const xmlDoc = new DOMParser().parseFromString(wrapped, "image/svg+xml");
    if (!xmlDoc.querySelector("parsererror") && xmlDoc.documentElement && xmlDoc.documentElement.tagName.toLowerCase() === "svg") {
      svg = xmlDoc.documentElement;
    } else {
      const htmlDoc = new DOMParser().parseFromString(wrapped, "text/html");
      svg = htmlDoc.querySelector("svg");
    }
    if (!svg || svg.tagName.toLowerCase() !== "svg") return null;
    sanitizeElement(svg);
    if (!svg.getAttribute("xmlns")) svg.setAttribute("xmlns", "http://www.w3.org/2000/svg");
    if (!svg.getAttribute("viewBox") && svg.getAttribute("viewbox")) {
      svg.setAttribute("viewBox", svg.getAttribute("viewbox"));
    }
    return svg.outerHTML;
  }

  function parseFences(md) {
    const parts = String(md || "").split("```");
    const out = [];
    for (let i = 0; i < parts.length; i++) {
      if (i % 2 === 0) {
        out.push({ type: "text", text: parts[i] });
        continue;
      }
      const nl = parts[i].indexOf("\n");
      const lang = (nl >= 0 ? parts[i].slice(0, nl) : parts[i]).trim().split(/\s+/)[0].toLowerCase();
      const code = (nl >= 0 ? parts[i].slice(nl + 1) : "").replace(/\n$/, "");
      out.push({ type: "fence", lang, code, closed: i < parts.length - 1 });
    }
    return out;
  }

  function shouldRenderDiagram(fence, streaming) {
    if (!fence || fence.type !== "fence") return false;
    if (fence.lang !== "mermaid" && fence.lang !== "svg") return false;
    if (!fence.closed) return false;
    if (streaming && !fence.closed) return false;
    return true;
  }

  function themeName() {
    return root.matchMedia && root.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  function mermaidConfig() {
    const dark = themeName() === "dark";
    return {
      startOnLoad: false,
      securityLevel: "strict",
      theme: dark ? "dark" : "base",
      fontFamily: 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
      themeVariables: dark
        ? {
            background: "#1e2421",
            primaryColor: "#28302c",
            primaryTextColor: "#e9ece8",
            primaryBorderColor: "#5fb487",
            lineColor: "#9aa59f",
            secondaryColor: "#243226",
            tertiaryColor: "#141816",
            mainBkg: "#28302c",
            nodeBorder: "#5fb487",
            clusterBkg: "#1e2421",
            titleColor: "#e9ece8",
            edgeLabelBackground: "#1e2421",
            actorTextColor: "#e9ece8",
            signalColor: "#e9ece8",
            labelTextColor: "#e9ece8"
          }
        : {
            background: "#ffffff",
            primaryColor: "#ece8de",
            primaryTextColor: "#1d2320",
            primaryBorderColor: "#2f6b4f",
            lineColor: "#5d6762",
            secondaryColor: "#f6f4ef",
            tertiaryColor: "#ffffff",
            mainBkg: "#ece8de",
            nodeBorder: "#2f6b4f",
            clusterBkg: "#f6f4ef",
            titleColor: "#1d2320",
            edgeLabelBackground: "#ffffff",
            actorTextColor: "#1d2320",
            signalColor: "#1d2320",
            labelTextColor: "#1d2320"
          }
    };
  }

  function ensureMermaid() {
    const mermaid = root.mermaid;
    if (!mermaid) return null;
    mermaid.initialize(mermaidConfig());
    mermaidReady = true;
    return mermaid;
  }

  function downloadSvg(name, svg) {
    const blob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  }

  function diagramShell(kind, source) {
    const wrap = document.createElement("div");
    wrap.className = "diagram";
    wrap.dataset.kind = kind;
    const bar = document.createElement("div");
    bar.className = "diagram-bar";
    const label = document.createElement("span");
    label.textContent = kind === "svg" ? "SVG diagram" : "Mermaid diagram";
    const srcBtn = document.createElement("button");
    srcBtn.type = "button";
    srcBtn.dataset.diagramSrc = "1";
    srcBtn.textContent = "Show source";
    const dlBtn = document.createElement("button");
    dlBtn.type = "button";
    dlBtn.dataset.diagramDl = "1";
    dlBtn.textContent = "Download SVG";
    bar.append(label, srcBtn, dlBtn);
    const view = document.createElement("div");
    view.className = "diagram-view";
    const pre = document.createElement("pre");
    pre.className = "diagram-src hidden";
    pre.textContent = source;
    wrap.append(bar, view, pre);
    wrap._svg = "";
    wrap._source = source;
    return wrap;
  }

  function showFallback(wrap, source, lang) {
    wrap.classList.add("diagram-fallback");
    wrap.querySelector(".diagram-view").innerHTML = "";
    const pre = wrap.querySelector(".diagram-src");
    pre.classList.remove("hidden");
    pre.textContent = source;
    wrap.querySelector("[data-diagram-src]").textContent = "Hide source";
    wrap.querySelector(".diagram-bar span").textContent = (lang === "svg" ? "SVG" : "Mermaid") + " source";
  }

  async function renderMermaid(code) {
    const key = themeName() + "\n" + code;
    if (mermaidCache.has(key)) return mermaidCache.get(key);
    const mermaid = ensureMermaid();
    if (!mermaid) throw new Error("Mermaid is not loaded");
    const id = "lanternMmd" + (++mermaidSeq);
    const result = await mermaid.render(id, code);
    const svg = typeof result === "string" ? result : result.svg;
    const clean = sanitizeSvg(svg);
    if (!clean) throw new Error("Mermaid produced no SVG");
    mermaidCache.set(key, clean);
    return clean;
  }

  async function hydrateOne(wrap) {
    const kind = wrap.dataset.kind;
    const source = wrap._source || (wrap.querySelector(".diagram-src") || {}).textContent || "";
    wrap._source = source;
    try {
      let svg = null;
      if (kind === "svg") svg = sanitizeSvg(source);
      else svg = await renderMermaid(source);
      if (!svg) {
        showFallback(wrap, source, kind);
        return;
      }
      wrap._svg = svg;
      wrap.querySelector(".diagram-view").innerHTML = svg;
    } catch (err) {
      showFallback(wrap, source, kind);
    }
  }

  function upgrade(wrap) {
    if (wrap.querySelector(".diagram-view")) return wrap;
    const source = (wrap.querySelector(".diagram-src") || {}).textContent || wrap._source || "";
    const shell = diagramShell(wrap.dataset.kind, source);
    wrap.replaceWith(shell);
    return shell;
  }

  async function hydrate(container) {
    if (!container) return;
    const nodes = Array.from(container.querySelectorAll(".diagram[data-kind]"));
    for (const wrap of nodes) {
      const node = wrap.querySelector(".diagram-view") ? wrap : upgrade(wrap);
      if (node.dataset.ready === "1") continue;
      node.dataset.ready = "1";
      await hydrateOne(node);
    }
  }

  function placeholder(kind, source) {
    return diagramShell(kind, source);
  }

  document.addEventListener("click", (e) => {
    const srcBtn = e.target.closest("[data-diagram-src]");
    const dlBtn = e.target.closest("[data-diagram-dl]");
    if (srcBtn) {
      const wrap = srcBtn.closest(".diagram");
      const pre = wrap && wrap.querySelector(".diagram-src");
      if (!pre) return;
      const hidden = pre.classList.toggle("hidden");
      srcBtn.textContent = hidden ? "Show source" : "Hide source";
    }
    if (dlBtn) {
      const wrap = dlBtn.closest(".diagram");
      if (wrap && wrap._svg) downloadSvg((wrap.dataset.kind || "diagram") + ".svg", wrap._svg);
    }
  });

  if (root.matchMedia) {
    root.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      mermaidCache.clear();
      mermaidReady = false;
    });
  }

  root.LanternDiagrams = {
    sanitizeSvg,
    parseFences,
    shouldRenderDiagram,
    placeholder,
    hydrate,
    extractSvg,
    themeName
  };
})(window);
