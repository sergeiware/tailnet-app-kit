import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { asDeclaration, loadDeclaration } from "./declaration.js";
import { ICON_FILES, MANIFEST_ICONS } from "./icon-files.js";

export const MANIFEST_FILE = "manifest.webmanifest";

export function manifestFor(declaration) {
  const parsed = asDeclaration(declaration);
  return {
    name: parsed.title,
    short_name: parsed.short_name,
    start_url: ".",
    scope: ".",
    display: "standalone",
    theme_color: parsed.theme_color,
    background_color: parsed.background_color,
    icons: MANIFEST_ICONS.map((icon) => ({ ...icon })),
  };
}

function headTags(declaration) {
  const base = `/${declaration.id}/`;
  const tag = (name, attrs) => ({ tag: name, attrs, injectTo: "head" });
  return [
    tag("link", { rel: "manifest", href: `${base}${MANIFEST_FILE}`, crossorigin: "use-credentials" }),
    tag("link", { rel: "icon", href: `${base}favicon.ico`, sizes: "48x48" }),
    tag("link", { rel: "icon", href: `${base}favicon.svg`, type: "image/svg+xml" }),
    tag("link", { rel: "apple-touch-icon", href: `${base}apple-touch-icon.png` }),
    tag("meta", { name: "theme-color", content: declaration.theme_color }),
  ];
}

export function memberPlugin(declaration, { iconsDir } = {}) {
  const parsed = asDeclaration(declaration);
  let icons = iconsDir;
  return {
    name: "tailnet-app-kit:member",
    apply: "build",
    configResolved(config) {
      icons = icons ? resolve(config.root, icons) : resolve(config.root, "icons");
      const worker = config.plugins.find((plugin) => /pwa|service-?worker|workbox/i.test(plugin.name));
      if (worker) {
        throw new Error(
          `tailnet-app-kit: member app ${parsed.id} must not register a service worker; remove the ${worker.name} plugin`,
        );
      }
    },
    transformIndexHtml: { order: "post", handler: () => headTags(parsed) },
    generateBundle() {
      this.emitFile({ type: "asset", fileName: MANIFEST_FILE, source: `${JSON.stringify(manifestFor(parsed), null, 2)}\n` });
      for (const name of ICON_FILES) {
        let source;
        try {
          source = readFileSync(resolve(icons, name));
        } catch {
          this.error(`icon ${resolve(icons, name)} is missing; run tailnet-app-kit icons`);
        }
        this.emitFile({ type: "asset", fileName: name, source });
      }
    },
  };
}

export function memberConfig({ declaration = "webapp.toml", root = process.cwd(), iconsDir, apiPort } = {}) {
  const parsed = typeof declaration === "string" ? loadDeclaration(resolve(root, declaration)) : asDeclaration(declaration);
  const base = `/${parsed.id}/`;
  const config = { base, plugins: [memberPlugin(parsed, { iconsDir })] };
  if (apiPort !== undefined) {
    const upstream = `http://127.0.0.1:${apiPort}`;
    const strip = (path) => path.slice(base.length - 1);
    config.server = {
      proxy: {
        [`${base}api`]: { target: upstream, rewrite: strip },
        [`${base}healthz`]: { target: upstream, rewrite: strip },
      },
    };
  }
  return config;
}
