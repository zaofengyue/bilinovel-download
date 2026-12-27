# Windows 轻小说下载器

支持哔哩轻小说与轻小说文库，提供本地 Web 界面、Windows 托盘和命令行。Web 版可选择 EPUB、UTF-8 TXT 或同时导出两种格式，也支持简繁转换。

## Windows 便携版

完整解压 ZIP，保留 EXE 旁的 `_internal` 文件夹，双击 `bilinovel-downloader.exe`。程序会打开本地网页，退出时使用系统托盘菜单。默认成品在 `download/`，配置、书架和缓存位于 `data/`。升级前退出旧版并备份这两个目录。

- 新文件名包含站点书号和卷序号。例如 `[2704-001] 书名-第一卷.epub` 和 `[w_2704-001] 书名-第一卷.epub` 分别属于两个站点。旧版导出的文件保留原名。同一来源、书号、卷序和名称的再次导出仍会更新原文件。
- 两站浏览器配置分开保存。轻小说文库优先使用已有的登录记录。如果登录失效，可在设置中重新登录。不要对外分享浏览器配置目录或 Cookie 文件。
- 书架检查更新会比较卷名及章节标题、顺序和链接路径。旧书架第一次检查时建立基准。仅修改正文、目录完全不变时，需要删除该卷缓存再重新下载。
- SQLite 批量登记目录，缓存按章节和插图断点续传。顺序、标题或地址变动的章节会重新下载。移动整个便携目录后，旧版标准目录下的章节和图片仍可用于离线重打包。
- 正常下载拒绝空卷和异常空白正文页。EPUB 会检查 ZIP、XML、阅读顺序和图片引用。源站确认失效的 404/410 插图会跳过并记录警告。缓存页的手动导出或强制重打包可生成不完整文件。
- 仅 TXT 模式跳过图片。第一次从纯文本缓存升级为带图 EPUB 时需要重新抓取章节。使用完整图文缓存导出 TXT 不会使该缓存降级。

## 安装依赖

```powershell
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

## 离线测试

安装依赖后执行以下命令。测试使用临时目录和模拟页面，无需登录或访问小说站。

```powershell
python -X utf8 -m unittest discover -s tests -v
```
