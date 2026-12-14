# reimburse-pack

一个标准 Agent Skill 与跨平台命令行工具，用于把本地票据文件夹（PDF / PNG / JPG / WEBP / HEIC）或配置好的远程发票夹，一键合成符合贴票规范的 **A4 纵向可打印报销单 PDF**。

全链路仅依赖单一 Python 库 `pymupdf`，无需安装 Excel、WPS 或 LibreOffice。

## 特性

- **原生矢量报销单封面**：自动匹配 Windows / macOS / Linux 系统宋体，支持 1~7 行单联（与第 1 张票据共页省纸）和 8~14 行双联（独占首页并带裁切虚线）。
- **防篡改金额格式化**：自动生成 `万 仟 佰 拾 元 角 分` 逐位防篡改大写与 8 栏人民币数字格（自动补 `￥` 符号）。
- **A4 纵向双拼 = A5 横向 1:1**：保留 PDF 可见区（`CropBox`）1:1 比例不放大，竖版行程单和长截图自动旋转 90° 横放，并按封面明细顺序及「发票 → 行程单 → 附件」自动排序。
- **配置驱动与完全脱敏**：公司专属科目表、AI 工具字典、事由模板及远程发票夹协议全部通过本地 JSON 配置注入，仓库内不包含任何真实组织信息或凭据。

## 安装

将整个技能目录放入目标 AI 代理的技能目录，目录名保留为 `reimburse-pack`，保留 `SKILL.md`、`scripts/`、`references/` 与 `assets/`：

| 代理 | 常见用户级位置 |
| --- | --- |
| Codex | `~/.agents/skills/reimburse-pack/` |
| Claude Code | `~/.claude/skills/reimburse-pack/` |

运行环境二选一：
- **推荐（装有 `uv`）**：直接运行 `uv run scripts/reimburse.py ...`，自动隔离并安装 `pymupdf`。
- **标准 Python 3.10+**：执行 `pip install -r requirements.txt` 后运行 `python3 scripts/reimburse.py ...`。

## 配置

将 [config.example.json](assets/config.example.json) 复制为根目录下的 `config.local.json`（已被 `.gitignore` 忽略），或放到任意私有路径并通过 `--config` / 环境变量 `REIMBURSE_PACK_CONFIG` 指定。

详细字段与远程协议映射说明见 [配置说明](references/configuration.md)。

## 使用

```bash
# 1. 扫描本地票据文件夹，生成可核对的 manifest.json
uv run scripts/reimburse.py scan ./my-tickets -o ./out/202612 --dept "研发部" --person "张三"

# 或从配置好的远程发票夹拉取（传入浏览器复制的 cURL 或 @文件路径）
uv run scripts/reimburse.py scan --remote-curl @query.curl -o ./out/202612

# 2. 确认并按需修改 manifest.json 后，合成可打印 A4 PDF 及预览图
uv run scripts/reimburse.py build ./out/202612/manifest.json -o ./out/202612/报销单.pdf --preview
```

## 验证

```bash
uv run --with pymupdf python -m unittest discover -s tests -v
python3 -m compileall -q scripts tests
uv run scripts/reimburse.py --help
```

测试全部使用临时目录、内存生成的模拟票据以及本机随机端口上的模拟 HTTP 服务，不依赖外部网络或真实服务。

项目采用 [MIT License](LICENSE)。
