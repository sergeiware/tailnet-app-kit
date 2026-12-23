import { readFileSync, readdirSync, rmSync } from "node:fs";
import { join, relative } from "node:path";
import { runInNewContext } from "node:vm";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { ICON_FILES } from "../../js/icon-files.js";
import { manifestFor, memberConfig } from "../../js/vite.js";
import { buildFrontend, REGISTERING_MAIN, writeFrontend } from "./frontend.js";
import { EXAMPLE_DECLARATION, scratch, withoutLine } from "./helpers.js";

let directory;

beforeEach(() => {
  directory = scratch("tak-vite-");
});

afterEach(() => {
  rmSync(directory, { recursive: true, force: true });
});

function files(root) {
  return readdirSync(root, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => relative(root, join(entry.parentPath, entry.name)))
    .sort();
}

function bootRecordingRegistrations(dist) {
  const html = readFileSync(join(dist, "index.html"), "utf8");
  const calls = [];
  const sandbox = {
    navigator: { serviceWorker: { register: (...args) => calls.push(args) } },
    document: {
      body: { dataset: {} },
      createElement: () => ({ relList: { supports: () => true } }),
      querySelectorAll: () => [],
    },
  };
  for (const [, src] of html.matchAll(/<script[^>]*src="([^"]+)"/g)) {
    runInNewContext(readFileSync(join(dist, src.replace(/^\/fleet-ops\//, "")), "utf8"), sandbox);
  }
  return { calls, booted: sandbox.document.body.dataset.booted };
}

describe("memberConfig", () => {
  it("should emit the WA-10 manifest from the declaration, every icon and prefixed asset URLs", async () => {
    const dist = await buildFrontend(await writeFrontend(directory));
    const manifest = JSON.parse(readFileSync(join(dist, "manifest.webmanifest"), "utf8"));
    expect(manifest).toEqual({
      name: "Fleet operations",
      short_name: "Fleet ops",
      start_url: ".",
      scope: ".",
      display: "standalone",
      theme_color: "#0f172a",
      background_color: "#0f172a",
      icons: [
        { src: "pwa-64x64.png", sizes: "64x64", type: "image/png" },
        { src: "pwa-192x192.png", sizes: "192x192", type: "image/png" },
        { src: "pwa-512x512.png", sizes: "512x512", type: "image/png" },
        { src: "maskable-icon-512x512.png", sizes: "512x512", type: "image/png", purpose: "maskable" },
      ],
    });
    for (const name of ICON_FILES) {
      expect(readFileSync(join(dist, name)).equals(readFileSync(join(directory, "icons", name))), name).toBe(true);
    }
    const html = readFileSync(join(dist, "index.html"), "utf8");
    expect(html).toContain('<link rel="manifest" href="/fleet-ops/manifest.webmanifest" crossorigin="use-credentials">');
    expect(html).toContain('<link rel="apple-touch-icon" href="/fleet-ops/apple-touch-icon.png">');
    expect(html).toContain('<meta name="theme-color" content="#0f172a">');
    const urls = [...html.matchAll(/(?:src|href)="([^"]+)"/g)].map(([, url]) => url).filter((url) => !url.startsWith("./"));
    expect(urls.length).toBe(5);
    expect(urls.some((url) => /^\/fleet-ops\/assets\/.*\.js$/.test(url))).toBe(true);
    for (const url of urls) expect(url, url).toMatch(/^\/fleet-ops\//);
  });

  it("should emit no service worker and register none when the frontend boots", async () => {
    const dist = await buildFrontend(await writeFrontend(directory));
    const emitted = files(dist);
    expect(emitted.filter((name) => /(^|\/)(sw|service-?worker|workbox[^/]*|registerSW)\.js$/i.test(name))).toEqual([]);
    for (const name of emitted.filter((file) => file.endsWith(".js"))) {
      expect(readFileSync(join(dist, name), "utf8"), name).not.toContain("serviceWorker");
    }
    expect(bootRecordingRegistrations(dist)).toEqual({ calls: [], booted: "yes" });
  });

  it("should record the registration a frontend makes, so the stub can catch one", async () => {
    const dist = await buildFrontend(await writeFrontend(directory, { main: REGISTERING_MAIN }));
    expect(bootRecordingRegistrations(dist).calls).toEqual([["sw.js"]]);
  });

  it("should fail the build naming theme_color when the declaration lacks it", async () => {
    await writeFrontend(directory, { declaration: withoutLine(EXAMPLE_DECLARATION, "theme_color") });
    await expect(buildFrontend(directory)).rejects.toThrow(/theme_color: is required/);
  });

  it("should fail the build naming a service-worker plugin added beside the preset", async () => {
    await writeFrontend(directory, { extraPlugins: '{ name: "vite-plugin-pwa" }' });
    await expect(buildFrontend(directory)).rejects.toThrow(/must not register a service worker; remove the vite-plugin-pwa plugin/);
  });

  it("should fail the build naming an icon that was never generated", async () => {
    await writeFrontend(directory, { icons: false });
    await expect(buildFrontend(directory)).rejects.toThrow(/icon .*apple-touch-icon\.png is missing; run tailnet-app-kit icons/);
  });

  it("should proxy the prefixed API and health routes to the API port, unprefixed", () => {
    const config = memberConfig({ declaration: { ...declarationData(), id: "queue" }, apiPort: 8400 });
    expect(config.base).toBe("/queue/");
    const api = config.server.proxy["/queue/api"];
    expect(api.target).toBe("http://127.0.0.1:8400");
    expect(api.rewrite("/queue/api/tasks")).toBe("/api/tasks");
    expect(config.server.proxy["/queue/healthz"].rewrite("/queue/healthz")).toBe("/healthz");
    expect(memberConfig({ declaration: declarationData() }).server).toBeUndefined();
  });

  it("should describe the manifest of any valid declaration", () => {
    expect(manifestFor({ ...declarationData(), title: "Queue", short_name: "Q" })).toMatchObject({
      name: "Queue",
      short_name: "Q",
    });
  });
});

function declarationData() {
  return {
    id: "fleet-ops",
    title: "Fleet operations",
    short_name: "Fleet ops",
    health: "/healthz",
    theme_color: "#0f172a",
    background_color: "#0f172a",
    start: ["node", "server.js"],
  };
}
