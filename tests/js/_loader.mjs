import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPTS_DIR = path.resolve(HERE, "..", "..", "src", "corbula", "ui", "scripts");
const SCRIPTS_URL_PREFIX = pathToFileURL(SCRIPTS_DIR + path.sep).href;

export async function resolve(specifier, context, nextResolve) {
  if (specifier.startsWith("/scripts/")) {
    const target = path.join(SCRIPTS_DIR, specifier.slice("/scripts/".length));
    return {
      url: pathToFileURL(target).href,
      shortCircuit: true,
    };
  }
  return nextResolve(specifier, context);
}

export async function load(url, context, nextLoad) {
  if (url.startsWith(SCRIPTS_URL_PREFIX) && url.endsWith(".js")) {
    const source = fs.readFileSync(fileURLToPath(url), "utf8");
    return {
      format: "module",
      source,
      shortCircuit: true,
    };
  }
  return nextLoad(url, context);
}
