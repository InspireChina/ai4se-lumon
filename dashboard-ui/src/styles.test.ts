import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

const styles = readFileSync("src/styles.css", "utf8");

it.each([["zh-CN", "PingFang SC"], ["zh-TW", "PingFang TC"]])("loads bundled Inter and preserves %s and monospace fallbacks", (lang, fallback) => {
  const style = document.createElement("style");
  style.textContent = styles;
  const code = document.createElement("code");
  const previousLang = document.documentElement.getAttribute("lang");
  document.head.appendChild(style);
  document.body.appendChild(code);
  try {
    document.documentElement.lang = lang;
    const root = getComputedStyle(document.documentElement);
    expect(root.getPropertyValue("--lumon-font-ui")).toMatch(/^"Inter",\s*var\(--lumon-font-cjk\)/);
    expect(root.getPropertyValue("--lumon-font-cjk")).toContain(fallback);
    const faces = Array.from(style.sheet!.cssRules)
      .filter((rule): rule is CSSFontFaceRule => rule.type === CSSRule.FONT_FACE_RULE)
      .filter(rule => rule.style.getPropertyValue("font-family") === '"Inter"');
    expect(faces.map(rule => rule.style.getPropertyValue("font-weight"))).toEqual(["100 900"]);
    const path = "/fonts/InterVariable.woff2";
    expect(faces[0].style.getPropertyValue("src")).toContain(path);
    expect(readFileSync(`public${path}`).subarray(0, 4).toString()).toBe("wOF2");
    expect(getComputedStyle(code).fontFamily).toContain("monospace");
  } finally {
    if (previousLang === null) document.documentElement.removeAttribute("lang");
    else document.documentElement.lang = previousLang;
    code.remove();
    style.remove();
  }
});

it.each(["warning", "ready", "danger", "neutral"])("preserves the %s badge color inside delivery facts", (tone) => {
  const style = document.createElement("style");
  style.textContent = styles;
  const container = document.createElement("div");
  container.innerHTML = `
    <div class="delivery-facts"><div>
      <span>Status</span><span class="status-pill status-${tone}">Status value</span>
    </div></div>
    <details class="delivery-activity-details"><summary>
      View activity <span class="status-pill status-${tone}">Live</span>
    </summary></details>`;
  document.head.appendChild(style);
  document.body.appendChild(container);
  try {
    const badge = container.querySelector(".delivery-facts .status-pill")!;
    const reference = container.querySelector("summary .status-pill")!;
    const label = container.querySelector(".delivery-facts span:first-child")!;
    expect(getComputedStyle(reference).color).not.toBe("");
    expect(getComputedStyle(badge).color).toBe(getComputedStyle(reference).color);
    expect(getComputedStyle(badge).fontSize).toBe(getComputedStyle(reference).fontSize);
    expect(getComputedStyle(label).fontSize).toBe("11px");
  } finally {
    container.remove();
    style.remove();
  }
});
