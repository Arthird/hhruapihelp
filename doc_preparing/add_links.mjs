import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

import yaml from "js-yaml";
import slugify from "slugify";

export const REDOC_BASE_URL = "https://api.hh.ru/openapi/redoc";

const OPERATION_HEADING_RE = /^## ([A-Za-z0-9_.-]+)\s*$/;
const OPERATION_ANCHOR_RE = /^<a id="opId([^"]+)"><\/a>\s*$/;
const H1_RE = /^<h1[^>]*>(.*?)<\/h1>\s*$/;
const DOCUMENTATION_LINE_RE = /^\s*Документация:\s+https:\/\/api\.hh\.ru\/openapi\/redoc(?:#\S+)?\s*$/;
const DOCUMENTATION_BLOCK_RE =
  /(?:^|\n)\s*Документация:\s+https:\/\/api\.hh\.ru\/openapi\/redoc(?:#\S+)?[ \t]*(?=\n|$)/g;
const HTTP_METHODS = new Set(["get", "post", "put", "patch", "delete", "options", "head"]);

export function safeSlugify(value) {
  const slug = slugify(value);
  if (slug) return slug;

  return value
    .toString()
    .toLowerCase()
    .replace(/\s+/g, "-")
    .replace(/&/g, "-and-")
    .replace(/--+/g, "-")
    .replace(/^-+/, "")
    .replace(/(?<!-)-+$/, "");
}

export function documentationUrl(tag, operationId) {
  const tagSlug = safeSlugify(tag).replace(/\\/g, "%5C");
  return `${REDOC_BASE_URL}#tag/${tagSlug}/operation/${operationId}`;
}

export function extractOperationTags(spec) {
  const operations = new Map();
  for (const pathItem of Object.values(spec.paths ?? {})) {
    if (!pathItem || typeof pathItem !== "object") continue;
    for (const [method, operation] of Object.entries(pathItem)) {
      if (!HTTP_METHODS.has(method.toLowerCase()) || !operation || typeof operation !== "object") {
        continue;
      }
      if (!operation.operationId) continue;
      const tags = Array.isArray(operation.tags)
        ? operation.tags.filter((tag) => typeof tag === "string" && tag.trim())
        : [];
      operations.set(operation.operationId, tags);
    }
  }
  return operations;
}

export function addDocumentationLinks(markdown, operations) {
  const normalized = markdown.replace(/\r\n/g, "\n").replace(DOCUMENTATION_BLOCK_RE, "");
  const hasTrailingNewline = normalized.endsWith("\n");
  const lines = (hasTrailingNewline ? normalized.slice(0, -1) : normalized).split("\n");
  const output = [];
  let currentSection = null;

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index] ?? "";
    const h1 = line.match(H1_RE);
    if (h1) currentSection = h1[1];

    const heading = line.match(OPERATION_HEADING_RE);
    if (!heading || !operations.has(heading[1])) {
      output.push(line);
      continue;
    }

    let next = index + 1;
    let anchorIndex = -1;
    while (next < lines.length) {
      if (OPERATION_ANCHOR_RE.test(lines[next] ?? "")) {
        anchorIndex = next;
        break;
      }
      if ((lines[next] ?? "").startsWith("<h1") || (lines[next] ?? "").startsWith("## ")) break;
      next += 1;
    }
    const anchor = anchorIndex >= 0 ? lines[anchorIndex].match(OPERATION_ANCHOR_RE) : null;
    if (!anchor || anchor[1] !== heading[1]) {
      output.push(line);
      continue;
    }

    const tags = operations.get(heading[1]);
    const selectedTag = tags.includes(currentSection) ? currentSection : tags[0];
    output.push(line);
    const middle = lines.slice(index + 1, anchorIndex).filter((item) => {
      if (DOCUMENTATION_LINE_RE.test(item)) return false;
      DOCUMENTATION_LINE_RE.lastIndex = 0;
      return true;
    });
    while (middle.length > 1 && middle[0].trim() === "") middle.shift();
    while (middle.length > 1 && middle[middle.length - 1].trim() === "") middle.pop();
    if (selectedTag) {
      output.push(...middle, `Документация: ${documentationUrl(selectedTag, heading[1])}`, "");
    } else {
      output.push(...middle);
    }
    output.push(lines[anchorIndex]);
    index = anchorIndex;
  }

  while (output.length > 0 && output[output.length - 1] === "") output.pop();
  return `${output.join("\n")}\n`;
}

function processFiles(sourcePath, markdownPath) {
  const spec = yaml.load(fs.readFileSync(sourcePath, "utf8"));
  const operations = extractOperationTags(spec);
  const markdown = fs.readFileSync(markdownPath, "utf8");
  fs.writeFileSync(markdownPath, addDocumentationLinks(markdown, operations), "utf8");
}

function main() {
  const cwd = process.cwd();
  const sourcePath = path.resolve(process.argv[2] ?? path.join(cwd, "input/openapi.yml"));
  const markdownPath = path.resolve(process.argv[3] ?? path.join(cwd, "output/openapi.md"));
  processFiles(sourcePath, markdownPath);
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href
) {
  main();
}
