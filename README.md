# BookCraft

跨平台个人电子书自动化工作流 CLI，为后续平滑迁移到 **NAS Docker 个人图书馆服务** 而设计。

## 核心功能

1. **Z-Library 搜书与下载**：集成 [heartleo/zlib](https://github.com/heartleo/zlib)，支持按书名、作者、ISBN 与格式（`epub` / `pdf` 等）精准筛选并下载。
2. **电子书优化与美化（智能双模式）**：
   * **元数据与高清封面**：自动聚合豆瓣、Apple Books、Google Books、Open Library，自动比对像素分辨率并嵌入**最高清 RGB JPEG 封面**（按 EPUB2 + EPUB3 双规范声明，确保 Kindle 锁屏与书架清晰显示封面）。
   * **无损优化模式（默认 `lossless`）**：保留原书优秀排版，补全元数据、替换高清封面，并修复导致亚马逊 Send to Kindle 拒收或中文乱码的常见问题（UTF-8 XML 声明、`dc:language`、无压缩 `mimetype` 置顶打包）。
   * **深度中文精排模式（`--deep`）**：针对烂排版书，注入中文精排 CSS（规范首行缩进、行距、章节标题层级、引用块、插图自适应，且不锁死 Kindle 字体和夜间模式）并清理冲突的内联字号/颜色样式。
3. **亚马逊原生 Send to Kindle 推送（非邮箱）**：
   * 基于 [stkclient](https://github.com/maxdjohnson/stkclient) 实现 OAuth PKCE 登录 + 亚马逊 `stkservice` / S3 直传，无需配置 SMTP 邮箱和白名单，无邮箱附件大小限制，可指定推送到特定 Kindle 设备。

---

## 快速开始

### 1. 安装 BookCraft

```bash
git clone https://github.com/Youngstack/bookcraft.git
cd bookcraft
uv venv && source .venv/bin/activate
uv pip install -e .
```

### 2. 安装 Z-Library CLI（用于搜书和下载）

```bash
# macOS / Linux
brew install heartleo/tap/zlib-cli

# Windows
winget install --id heartleo.zlib --exact

# 查找可用镜像并登录你的 Z-Library 账号
zlib doctor
zlib login --domain <可用镜像地址>
```

### 3. 登录亚马逊原生 Send to Kindle（只需一次）

```bash
bookcraft kindle login
```

按提示在浏览器打开 OAuth 登录链接，完成登录后将跳转 URL 粘贴回终端即可（不存储明文密码，凭证默认保存在 `~/.bookcraft/stk_client.json`）。

### 4. 检查环境

```bash
bookcraft doctor
```

---

## 常用命令

### 一条龙流水线（搜书 → 下载 → 优化 → 推送）

```bash
# 搜索《三体》epub，交互选择版本，默认无损优化并直接原生推送到 Kindle
bookcraft pipeline "三体" --ext epub --send

# 如果下载的书排版较差，加上 --deep 开启深度中文精排
bookcraft pipeline "三体" --ext epub --deep --send
```

### 分步使用

```bash
# 1. 搜索 Z-Library
bookcraft search "置身事内" --ext epub

# 2. 下载指定版本
bookcraft download "123456:abcdef"

# 3. 优化本地 EPUB（默认无损模式；加 --deep 开启深度中文精排）
bookcraft optimize ./downloads/book.epub
bookcraft optimize ./downloads/book.epub --deep --cover-url "https://..."

# 4. 原生 Send to Kindle 推送
bookcraft kindle devices
bookcraft kindle send ~/.bookcraft/library/置身事内.epub
bookcraft kindle send ~/.bookcraft/library/置身事内.epub --device <设备序列号>
```

---

## 配置与未来 NAS Docker 迁移

复制 `config.example.yaml` 为 `~/.config/bookcraft/config.yaml` 即可自定义工作目录、元数据抓取源顺序、默认排版模式与默认推送设备。

所有核心路径与配置同时支持环境变量覆盖（`BOOKCRAFT_DATA_DIR`、`BOOKCRAFT_DOWNLOAD_DIR`、`BOOKCRAFT_OUTPUT_DIR`、`BOOKCRAFT_KINDLE_TOKEN`、`BOOKCRAFT_DOUBAN_COOKIE`），方便后续直接封装为 NAS Docker + Web 服务。
