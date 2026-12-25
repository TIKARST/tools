# TIKARST · 在线效率工具箱

个人轻量级实用工具集合，坚持**“零构建链、单文件优先、打开即用”**原则。无需安装 npm/Node/构建工具，所有核心工具均以纯静态 HTML 形式托管于 GitHub Pages；部分 AI 增强功能可选配本地 Python + Ollama 代理联动。

- **在线入口（GitHub Pages）**：`https://tikarst.github.io/tools/`
- **仓库地址**：`https://github.com/TIKARST/tools`
- **静态托管说明**：仓库根目录已包含 `.nojekyll`，GitHub Pages 会直接按子目录静态发布，每个子目录的 `index.html` 均可独立访问，也可直接下载单文件到本地双击打开。

---

## 工具清单总表

| 工具名称 | 访问路径 | 核心功能 | 运行方式 |
| :--- | :--- | :--- | :--- |
| **墨矢工坊 · Vector Studio** | `./vector_studio/` | 位图转矢量描摹（彩色分层 / 书法水墨）、边缘智能去白底、杂色剔除、反白提取、局部框选、透明 PNG / Illustrator `.ai` 导出、AI 口语化 JSON 切片精修 | 基础描摹与导出：**纯前端即开即用**<br/>AI 口语精修：**需本地 Python + Ollama 代理** |
| **Album Studio · AI 画册排版工作台** | `./album_studio/` | 印前出血与四角裁切线、双面对开镜像订口、本地图库拖拽与文件名自动配图、AI JSON 批量生成整本画册、工程配置导入导出、矢量 PDF 打印导出 | **纯前端即开即用**（完全离线） |
| **3ds Max + V-Ray 全功能中英文对照** | `./3dmax_vray_glossary/` | 收录菜单栏、快捷键、修改器、可编辑多边形、V-Ray 渲染/灯光/材质等中英文对照与参数提示，支持实时检索、分类筛选、卡片/表格视图切换及一键复制 | **纯前端即开即用**（完全离线） |
| **本地极简录屏工具** | `./local_screen_recorder/` | 基于浏览器原生 `getDisplayMedia` / `MediaRecorder` 的免安装录屏工具，支持系统音与麦克风混音、3 秒倒计时、帧率/码率/格式选择、回放与本地下载 | **纯前端即开即用**（完全离线，需 `HTTPS` / `localhost` 或本地 Chrome/Edge/Firefox） |
| **离线万年历 · 节气干支检索** | `./wannianli/` | 基于天文定朔定气算法（1900–2100 年），支持公农历互查、精确交节时刻、四柱干支与纳音、建除/旬空/冲煞、十二时辰切换及多维搜索 | **纯前端即开即用**（完全离线） |

---

## 目录结构

```text
tools/
├── index.html                  # 工具箱总导航页
├── README.md                   # 项目说明与启动指南
├── .nojekyll                   # 禁用 GitHub Pages 的 Jekyll 处理
├── .gitignore                  # Git 忽略规则
├── vector_studio/              # 墨矢工坊（位图矢量化 + 可选 AI 精修）
│   ├── index.html
│   └── ollama_svg_proxy.py     # 本地 Ollama 意图解析代理服务 v2.2
├── album_studio/               # 印刷级 AI 画册排版工作台
│   └── index.html
├── 3dmax_vray_glossary/        # 3ds Max + V-Ray 中英文速查表
│   └── index.html
├── local_screen_recorder/      # 本地屏幕与音频录制工具
│   └── index.html
└── wannianli/                  # 离线万年历与节气干支检索
    └── index.html
```

---

## 本地运行与启动指南

### 1. 纯前端工具
大多数工具直接用现代浏览器（Chrome / Edge / Firefox）打开对应的 `index.html` 即可使用。若涉及浏览器权限限制（如录屏接口），可通过本地静态服务访问：

```powershell
# 在 tools 仓库根目录执行（需 Python 3）
python -m http.server 8000
# 浏览器访问 http://127.0.0.1:8000/
```

### 2. 联动 `vector_studio` 本地 AI 口语精修（可选）

**前置依赖：**
- Python 3.8+（仅使用标准库，无需额外 `pip install`）
- [Ollama](https://ollama.com/) 本地服务已安装并运行（默认地址 `http://127.0.0.1:11434`）
- 已拉取默认模型 `gemma4:e4b`（代理会自动兼容 `gemma4-e4b:latest` 等别名及已加载的热模型）

```powershell
# 1) 拉取并确认 Ollama 模型
ollama pull gemma4:e4b
ollama list

# 2) 启动本地意图解析代理（默认监听 http://127.0.0.1:8787）
cd vector_studio
python ollama_svg_proxy.py
```

**常用启动参数 / 环境变量：**

```powershell
python ollama_svg_proxy.py `
  --host 127.0.0.1 `
  --port 8787 `
  --ollama-url http://127.0.0.1:11434 `
  --model gemma4:e4b `
  --intent-timeout 120 `
  --keep-alive 15m
```

- 代理启动后会直连本地 Ollama（自动绕过 Clash/v2ray 等系统代理），并在 `/api/health` 中返回已安装/热驻留模型及运行配置。
- CORS 默认仅允许 `https://tikarst.github.io`、`http://127.0.0.1`、`http://localhost` 与 `null`（本地 `file://` 打开），如需添加自定义域名可通过环境变量 `ALLOWED_ORIGINS`（逗号分隔）扩展。
- 在 `vector_studio` 右侧栏「4. AI 口语精修 → 本地服务配置」中可点击 `↻` 重新探测模型，配置会自动保存到 `localStorage`。
- 代理主要接口：`/api/health`、`/api/tags`、`/api/ps`、`/api/parse-intent`、`/api/refine-svg`（实验保留）。

---

## 后续维护与新增工具约定

1. **目录结构**：每款新工具独立一个英文小写下划线子目录（如 `new_tool/`），入口文件统一命名为 `index.html`。
2. **轻量优先**：保持原生 HTML/CSS/JS 单文件结构，避免引入 React/Vite/npm 等重型构建链；第三方脚本优先本地化放置，避免强依赖国内访问不稳定的外部 CDN。
3. **首页收录**：新增工具后，在根目录 `index.html` 的 `.tool-grid` 中补充对应卡片，并同步更新顶部「已收录 N 款工具」徽标与本 `README.md` 工具清单表。
4. **安全底线**：本地辅助服务默认仅绑定 `127.0.0.1` 并严格限制 CORS 来源；临时测试文件、`*.bak*`、`*.log` 等不提交至仓库。
