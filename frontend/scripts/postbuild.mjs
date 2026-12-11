// Vite base:'./' 产出 "./assets/..."；但静态资源挂在 /static 下、
// index.html 在站点根，所以引用必须是 "static/assets/..."。
// 该改写在构建后原地完成，配合 api.py 的 <base href> 注入可同时
// 支持直连端口（/）与飞牛网关前缀（/app/shizhen/）两种访问形态。
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = dirname(fileURLToPath(import.meta.url));
const indexPath = resolve(root, "../../src/shizhen/static/index.html");

let html = readFileSync(indexPath, "utf8");
const before = html;
html = html.replaceAll('"./assets/', '"static/assets/');
html = html.replaceAll("'./assets/", "'static/assets/");
if (html === before) {
  console.warn("[postbuild] no ./assets/ references found — unexpected");
  process.exitCode = 1;
} else {
  writeFileSync(indexPath, html);
  console.log("[postbuild] rewrote asset base to static/assets/");
}
