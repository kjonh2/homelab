import { readFile, mkdir, rename, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const portalDir = path.resolve(scriptDir, "..");
const repoDir = path.resolve(portalDir, "..");
const sourcePath = path.join(portalDir, "src/data/design-tokens.json");
const data = JSON.parse(await readFile(sourcePath, "utf8"));

if (data.schemaVersion !== 3 || data.$schema !== "./design-tokens.schema.json") {
  throw new Error("Unsupported design token schema version.");
}

const tokenNames = {
  background: "bg",
  surface: "panel",
  surfaceRaised: "panel-2",
  border: "line",
  text: "text",
  muted: "muted",
  primary: "purple",
  primaryStrong: "purple-2",
  positive: "mint",
  attention: "amber",
  danger: "danger",
};
const colorEntries = Object.entries(tokenNames).map(([sourceName, cssName]) => {
  const value = data.colors?.[sourceName];
  if (typeof value !== "string" || !/^#[0-9a-fA-F]{6}$/.test(value)) {
    throw new Error(`Invalid color token: ${sourceName}`);
  }
  return { sourceName, cssName, value: value.toLowerCase() };
});
for (const name of ["body", "display"]) {
  if (typeof data.fonts?.[name] !== "string" || !data.fonts[name].trim()) {
    throw new Error(`Missing font token: ${name}`);
  }
}
const numericTokens = {
  typeScale: ["caption", "body", "bodyLarge", "title", "display"],
  spacing: ["xs", "sm", "md", "lg", "xl", "2xl"],
  radii: ["sm", "md", "lg", "pill"],
};
for (const [group, names] of Object.entries(numericTokens)) {
  for (const name of names) {
    const value = data[group]?.[name];
    if (!Number.isInteger(value) || value <= 0 || value > 2048) {
      throw new Error(`Invalid numeric token: ${group}.${name}`);
    }
  }
}

const cssFont = (name) => `'${name.replaceAll("'", "\\'")}',ui-sans-serif,system-ui,sans-serif`;
const css = [
  ":root {",
  ...colorEntries.map(({ cssName, value }) => `  --${cssName}: ${value};`),
  `  --font-body: ${cssFont(data.fonts.body)};`,
  `  --font-display: ${cssFont(data.fonts.display)};`,
  ...numericTokens.typeScale.map((name) => `  --text-${name.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`)}: ${data.typeScale[name]}px;`),
  ...numericTokens.spacing.map((name) => `  --space-${name}: ${data.spacing[name]}px;`),
  ...numericTokens.radii.map((name) => `  --radius-${name}: ${data.radii[name]}px;`),
  "}",
  "",
].join("\n");

const androidNames = {
  background: "iku_background",
  surface: "iku_surface",
  surfaceRaised: "iku_surface_raised",
  border: "iku_border",
  text: "iku_text",
  muted: "iku_muted",
  primary: "iku_primary",
  primaryStrong: "iku_primary_strong",
  positive: "iku_positive",
  attention: "iku_attention",
  danger: "iku_danger",
};
const xmlEscape = (value) => value.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const xml = [
  '<?xml version="1.0" encoding="utf-8"?>',
  "<resources>",
  ...Object.entries(androidNames).map(([sourceName, resourceName]) => {
    const color = data.colors[sourceName].slice(1).toUpperCase();
    return `    <color name="${resourceName}">#FF${xmlEscape(color)}</color>`;
  }),
  ...numericTokens.typeScale.map((name) => {
    const resourceName = `iku_text_${name.replace(/[A-Z]/g, (letter) => `_${letter.toLowerCase()}`)}`;
    return `    <dimen name="${resourceName}">${data.typeScale[name]}sp</dimen>`;
  }),
  ...numericTokens.spacing.map((name) => `    <dimen name="iku_space_${name}">${data.spacing[name]}dp</dimen>`),
  ...numericTokens.radii.map((name) => `    <dimen name="iku_radius_${name}">${data.radii[name]}dp</dimen>`),
  "</resources>",
  "",
].join("\n");

async function replaceFile(destination, contents) {
  await mkdir(path.dirname(destination), { recursive: true });
  const temporary = `${destination}.${process.pid}.tmp`;
  await writeFile(temporary, contents, "utf8");
  await rename(temporary, destination);
}

await Promise.all([
  replaceFile(path.join(portalDir, "src/app/design-tokens.generated.css"), css),
  replaceFile(path.join(repoDir, "android/app/src/main/res/values/iku_design_tokens.generated.xml"), xml),
]);
console.log("Generated portal CSS and Android color resources from design-tokens.json");
