// Mistakes only, never style: the JS half of what ruff's `F` does for the Python.
import { readFileSync, readdirSync } from "node:fs";

// The UI is classic scripts sharing one global scope, so a name declared at the top level of one
// file is a real global in the others.
const DECL = /^(?:(?:async\s+)?function\*?|class)\s+([\w$]+)|^window\.([\w$]+)\s*=[^=]/gm;
const LIST = /^(?:const|let|var)\s+(.+)$/gm;

// `let a=f(x, y), b=[1, 2]` declares a and b: split on the commas outside any bracket.
function listed(text) {
  let depth = 0, part = "";
  const parts = [];
  for (const ch of text) {
    if ("([{".includes(ch)) depth++;
    if (")]}".includes(ch)) depth--;
    if (ch === "," && !depth) { parts.push(part); part = ""; } else part += ch;
    if (ch === ";" && !depth) break;
  }
  return [...parts, part].map(p => p.match(/^\s*([\w$]+)\s*(?:=|;|$)/)?.[1]).filter(Boolean);
}
const names = readdirSync("web/js").filter(f => f.endsWith(".js")).flatMap(f => {
  const src = readFileSync(`web/js/${f}`, "utf8");
  return [...[...src.matchAll(DECL)].map(m => m[1] || m[2]),
          ...[...src.matchAll(LIST)].flatMap(m => listed(m[1]))];
});
const BROWSER = ["window", "self", "document", "navigator", "location", "localStorage", "sessionStorage",
  "console", "fetch", "URL", "URLSearchParams", "Blob", "File", "FileReader", "FormData",
  "AbortController", "CSS", "Event", "CustomEvent", "KeyboardEvent", "Node", "HTMLElement",
  "Element", "customElements", "getComputedStyle", "matchMedia", "requestAnimationFrame",
  "cancelAnimationFrame", "setTimeout", "clearTimeout", "setInterval", "clearInterval",
  "performance", "MutationObserver", "ResizeObserver", "IntersectionObserver", "history",
  "innerWidth", "innerHeight", "addEventListener", "removeEventListener", "crypto", "Image",
  "TextDecoder", "TextEncoder", "DOMParser", "queueMicrotask", "NodeFilter"];

export default [{
  files: ["web/js/**/*.js"],
  languageOptions: {
    sourceType: "script", ecmaVersion: 2024,
    globals: Object.fromEntries([...BROWSER, ...names].map(n => [n, "writable"])),
  },
  rules: {
    "no-undef": "error", "no-dupe-keys": "error", "no-dupe-args": "error",
    "no-dupe-else-if": "error", "no-duplicate-case": "error", "no-unreachable": "error",
    "no-const-assign": "error", "no-func-assign": "error", "no-self-assign": "error",
    "use-isnan": "error", "valid-typeof": "error",
    "no-unused-vars": ["error", { vars: "local", args: "none", caughtErrors: "none" }],
  },
}];
