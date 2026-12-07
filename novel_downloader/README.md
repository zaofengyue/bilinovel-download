# 哔哩轻小说高可靠 EPUB 下载器（重构版）

专注于 [哔哩轻小说 (linovelib.com)](https://www.linovelib.com) 的高可靠小说下载与 EPUB 打包工具，提供 **本地 Web 界面** 与 **命令行 CLI** 两种使用方式。

## 核心特性

* **高可靠混合抓取**：使用 Playwright 持久化可见浏览器（默认复用本机 Edge，无需下载额外浏览器内核）+ 页面内一次性 JS 提取正文（自动剥离 `position: absolute` 干扰段）+ `httpx` 异步并发下载插图（失败自动回退浏览器拉取）。
* **SQLite 断点续传 & 原子写入**：每章正文和每张插图落盘均使用临时文件 + 原子替换，中断或失败后重新运行自动跳过已完成项，**仅重试失败项**。
* **严格校验，绝不产出残缺书**：
  * 图片下载后使用 Pillow 逐张校验完整性，并将 AVIF/WebP 自动转为通用 JPEG。
  * `woff2` 混淆字符自动还原，若存在未映射私用区字符会明确告警。
  * 整卷 100% 章节与图片校验通过后才生成 EPUB；生成后自动执行 EPUB 规范自检（`mimetype` 首个无压缩、XML 合法性、清单文件完整性）。
* **人工验证友好暂停**：遇到站点限流或人工校验页面时自动暂停，待用户在可见浏览器窗口完成处理后一键继续，不丢失任何进度。

## 安装依赖

```powershell
cd novel_downloader
pip install -r requirements.txt
```

> 默认优先调用本机已安装的 Microsoft Edge（`browser_channel: "msedge"`），无需再执行 `playwright install`。如果本机未安装 Edge/Chrome，可执行 `playwright install chromium`。

## 使用方式

### 1. 启动本地 Web 界面（推荐）

```powershell
python cli.py web
```

浏览器打开 `http://127.0.0.1:8765` 即可查询目录、勾选分卷下载、查看实时日志、管理缓存续传与重打包。

### 2. 命令行 CLI

```powershell
# 查询书号 2704 的目录
python cli.py catalog 2704

# 下载第 1 卷，或 1-3 卷，或 1,3,5 卷（再次运行自动断点续传/仅重试失败项）
python cli.py download 2704 1
python cli.py download 2704 1-3

# 查看所有本地缓存与完成进度
python cli.py status

# 仅从本地缓存重新打包 EPUB（不联网）
python cli.py repack 2704 1
```
