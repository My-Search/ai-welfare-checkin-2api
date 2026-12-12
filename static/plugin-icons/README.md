# 插件市场内置图标

Magpie 注册表里的 `icon` 多数是图标名（如 `minimax-color`、`trae`），本目录为这些
名字提供随应用内置的图片，避免插件中心运行时去外网抓取。

图片来自 [magpie-community/plugins](https://github.com/magpie-community/plugins)：

- `packages/agent-office/page/icons/`
- `packages/page-harnessweight/app/icons/`
- `packages/free-tokens/page/brand/`

遵循其 MIT 许可证（Copyright (c) 2026 magpie-community contributors），全文见同目录
`LICENSE`。

新增图标时直接放 `<name>.svg` / `<name>.png`（或 `webp` / `jpg` / `gif`）即可：
`app/plugin_market/icons.py` 会按「不含扩展名的文件名」建立索引，前端拿到的是
`/static/plugin-icons/<name>.<ext>`；目录里没有的名字会回退为通用字形。

内部使用 `fill="currentColor"` 的单色 SVG 放在 `mono/` 子目录：前端对
`/static/plugin-icons/mono/` 下的图标改用 CSS mask 上色，颜色跟随主题文字色，
避免经 `<img>` 加载时 `currentColor` 被固定成黑色而在深色主题下看不见。