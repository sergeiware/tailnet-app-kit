import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { generateAssets } from "@vite-pwa/assets-generator/api/generate-assets";
import { instructions } from "@vite-pwa/assets-generator/api/instructions";
import { minimal2023Preset } from "@vite-pwa/assets-generator/presets/minimal-2023";
import { ICON_FILES, ICON_SOURCE } from "./icon-files.js";

export { ICON_FILES, ICON_SOURCE };

const preset = {
  ...minimal2023Preset,
  apple: {
    ...minimal2023Preset.apple,
    padding: 0,
  },
  assetName(type, size) {
    if (type === "apple") return "apple-touch-icon.png";
    if (type === "maskable") return `maskable-icon-${size.width}x${size.height}.png`;
    return `pwa-${size.width}x${size.height}.png`;
  },
};

export async function generateIcons(iconsDir, outDir = iconsDir) {
  const source = join(iconsDir, ICON_SOURCE);
  let image;
  try {
    image = await readFile(source);
  } catch (error) {
    throw new Error(`icon source ${source} is missing: ${error.code ?? error.message}`);
  }
  const resolved = await instructions({
    imageResolver: () => image,
    imageName: source,
    originalName: ICON_SOURCE,
    preset,
    faviconPreset: "2023",
    htmlLinks: { xhtml: false, includeId: false },
    basePath: "/",
    resolveSvgName: () => "favicon.svg",
  });
  await generateAssets(resolved, true, outDir);
  await writeFile(join(outDir, "favicon.svg"), image);
  return [...ICON_FILES];
}

export async function checkIcons(iconsDir) {
  const scratch = await mkdtemp(join(tmpdir(), "tak-icons-"));
  try {
    await generateIcons(iconsDir, scratch);
    const committed = new Set(await readdir(iconsDir));
    const problems = [];
    for (const name of ICON_FILES) {
      if (!committed.has(name)) {
        problems.push(`${join(iconsDir, name)} is missing`);
        continue;
      }
      const [fresh, have] = await Promise.all([
        readFile(join(scratch, name)),
        readFile(join(iconsDir, name)),
      ]);
      if (!fresh.equals(have)) problems.push(`${join(iconsDir, name)} differs from regeneration`);
    }
    return problems;
  } finally {
    await rm(scratch, { recursive: true, force: true });
  }
}
