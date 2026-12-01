import { toText } from "hast-util-to-text";
import { createLowlight } from "lowlight";
import { visit } from "unist-util-visit";
import type { Element, ElementContent, Root } from "hast";
import bash from "highlight.js/lib/languages/bash";
import c from "highlight.js/lib/languages/c";
import cpp from "highlight.js/lib/languages/cpp";
import css from "highlight.js/lib/languages/css";
import diff from "highlight.js/lib/languages/diff";
import go from "highlight.js/lib/languages/go";
import java from "highlight.js/lib/languages/java";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import markdown from "highlight.js/lib/languages/markdown";
import plaintext from "highlight.js/lib/languages/plaintext";
import python from "highlight.js/lib/languages/python";
import rust from "highlight.js/lib/languages/rust";
import shell from "highlight.js/lib/languages/shell";
import sql from "highlight.js/lib/languages/sql";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";

const lowlight = createLowlight({
  bash,
  c,
  cpp,
  css,
  diff,
  go,
  java,
  javascript,
  json,
  markdown,
  plaintext,
  python,
  rust,
  shell,
  sql,
  typescript,
  xml,
  yaml,
});

lowlight.registerAlias({
  bash: ["sh", "zsh"],
  javascript: ["js", "jsx", "mjs", "cjs"],
  typescript: ["ts", "tsx"],
  python: ["py"],
  markdown: ["md"],
  xml: ["html", "svg"],
  yaml: ["yml"],
  plaintext: ["text", "txt"],
  diff: ["patch"],
  cpp: ["cc", "cxx", "c++", "hpp"],
  rust: ["rs"],
  go: ["golang"],
});

export interface RehypeHighlightLiteOptions {
  detect?: boolean;
  ignoreMissing?: boolean;
}

function extractLanguage(node: Element): string | false | undefined {
  const list = node.properties?.className;
  if (!Array.isArray(list)) return undefined;
  let found: string | undefined;
  for (const item of list) {
    const value = String(item);
    if (value === "no-highlight" || value === "nohighlight") return false;
    if (!found && value.startsWith("lang-")) found = value.slice(5);
    if (!found && value.startsWith("language-")) found = value.slice(9);
  }
  return found;
}

/**
 * Lightweight rehype syntax-highlighting plugin registering only the 18 coding
 * languages Quartz actually displays instead of lowlight's 37-language `common` set.
 */
export function rehypeHighlightLite(options: RehypeHighlightLiteOptions = {}) {
  const detect = options.detect ?? false;
  const ignoreMissing = options.ignoreMissing ?? true;

  return (tree: Root): void => {
    visit(tree, "element", (node: Element, _index, parent) => {
      if (
        node.tagName !== "code" ||
        !parent ||
        parent.type !== "element" ||
        parent.tagName !== "pre"
      ) {
        return;
      }
      const lang = extractLanguage(node);
      if (lang === false || (!lang && !detect)) return;

      const classList: string[] = Array.isArray(node.properties?.className)
        ? node.properties.className.map(String)
        : [];
      if (!node.properties) node.properties = {};
      node.properties.className = classList;
      if (!classList.includes("hljs")) classList.unshift("hljs");

      const text = toText(node, { whitespace: "pre" });
      try {
        const result = lang ? lowlight.highlight(lang, text) : lowlight.highlightAuto(text);
        if (!lang && result.data?.language) {
          classList.push(`language-${result.data.language}`);
        }
        if (result.children.length > 0) {
          node.children = result.children as ElementContent[];
        }
      } catch (err) {
        if (ignoreMissing && lang && /Unknown language/.test(String((err as Error)?.message ?? ""))) {
          return;
        }
        throw err;
      }
    });
  };
}
