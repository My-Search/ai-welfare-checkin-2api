/* ===== 主题模式（深色 / 浅色，默认深色）=====
 *
 * 主题只有两档，状态写在 <html data-theme="dark|light"> 上：
 *   - :root            → 深色调色板（默认，也是无 JS 时的兜底）
 *   - html[data-theme="light"] → 浅色调色板
 *
 * 选择存 localStorage（纯展示偏好，与 MODEL_MODE_KEY 同一套做法，不走服务端）；
 * base.html 里有一段内联脚本会在首次绘制前读它，避免刷新时闪一下浅色。
 *
 * 本文件独立于 app.js：登录页不加载 app.js，主题开关也得能用。
 */
(function () {
  "use strict";

  var THEME_KEY = "theme-mode";
  var DARK = "dark";
  var LIGHT = "light";

  function isTheme(v) {
    return v === DARK || v === LIGHT;
  }

  function current() {
    var t = document.documentElement.getAttribute("data-theme");
    return isTheme(t) ? t : DARK;
  }

  /** 应用主题：写属性 + 同步按钮的无障碍文案（图标由 CSS 按主题显隐）。 */
  function apply(theme) {
    if (!isTheme(theme)) theme = DARK;
    document.documentElement.setAttribute("data-theme", theme);
    var next = theme === DARK ? "浅色" : "深色";
    document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
      btn.setAttribute("aria-label", "切换到" + next + "模式");
      btn.setAttribute("title", "切换到" + next + "模式");
    });
    // 个别浏览器（尤其移动端）不会重绘 backdrop-filter 等合成层，强制一帧重排
    void document.documentElement.offsetHeight;
  }

  function save(theme) {
    try { localStorage.setItem(THEME_KEY, theme); } catch (e) { /* 隐私模式忽略 */ }
  }

  function toggle() {
    var next = current() === DARK ? LIGHT : DARK;
    apply(next);
    save(next);
    // 让页面里自定义的转场（渐变/背景）平滑过渡一次
    document.documentElement.classList.add("theme-changing");
    window.setTimeout(function () {
      document.documentElement.classList.remove("theme-changing");
    }, 320);
  }

  function init() {
    apply(current());
    document.addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-theme-toggle]");
      if (btn) {
        ev.preventDefault();
        toggle();
      }
    });
    // 多标签页 / 多窗口同步：另一个页面切换后本页跟着变
    window.addEventListener("storage", function (ev) {
      if (ev.key === THEME_KEY && isTheme(ev.newValue)) apply(ev.newValue);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
