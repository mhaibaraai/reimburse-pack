---
name: reimburse-pack
description: 极速生成可打印报销单 A4 PDF：支持从本地票据文件夹（PDF/PNG/JPG/HEIC）或配置好的远程发票夹接口（cURL/令牌）一键提取清单，按财务科目与 AI 工具规范自动聚合（防篡改大写金额、金额分栏、外币实付汇总、替票差额标注），原生矢量渲染封面并按 A4 纵向双拼 1:1 排版票据（零 Excel/LibreOffice 依赖）。当用户提到报销单、报账单、贴票、发票夹导出、合并发票打印或财务科目分类时使用。
---

# 报销单极速打包（零 Office 依赖跨平台版）

将「本地票据目录」或「配置好的远程发票夹接口」直接变成符合财务贴票规范的 **A4 纵向可打印 PDF**。
全链路仅依赖单一跨平台 Python 库 `pymupdf`（Windows / macOS / Linux 开箱即用，无需安装 Excel、WPS 或 LibreOffice）。

## 运行环境与配置

执行脚本前按本机环境自动选择命令前缀（下文统称 `<RUN>`），以技能目录下脚本绝对路径调用：

1. **装有 `uv`（推荐，零配置自动隔离依赖）**：`uv run /path/to/reimburse-pack/scripts/reimburse.py`
2. **标准 Python 3.10+ 环境**：`python3 /path/to/reimburse-pack/scripts/reimburse.py`（Windows 用 `python`；若缺包，先确认后执行 `pip install -r requirements.txt`）

配置按以下优先级自动加载，详细字段见 [配置说明](references/configuration.md)：
`--config <文件>` → 环境变量 `REIMBURSE_PACK_CONFIG` → 技能根目录 `settings.local.json` → 内置通用模板 [config.example.json](assets/config.example.json)。

> 个人与公司专属配置（部门、报销人、科目字典、远程发票夹地址与令牌）应放在技能目录外的个人 `settings.local.json`（或根目录 `settings.local.json`，已加入 `.gitignore`）。脚本支持在私有配置的 `remote.token` 或 `remote.token_env` 指定的环境变量读取令牌，两者不能同时设置，不自动读取 `.env`。不要查看、输出或提交用户的真实令牌、凭证或个人票据。

## 两步标准流程

### 第 1 步：采集票据 + 视觉补全 + 一次确认

根据用户输入任选其一生成 `<输出目录>/manifest.json`：

```bash
# A. 本地文件夹（支持 PDF / PNG / JPG / WEBP / HEIC）
<RUN> scan "<票据文件夹>" -o "<输出目录>" [--dept "<部门>"] [--person "<报销人>"]

# B. 远程发票夹（从私有配置的 remote.token / token_env 读取令牌，或临时传入 cURL / @文件路径）
<RUN> scan --remote --config /path/to/settings.local.json -o "<输出目录>" [--dept "<部门>"]
<RUN> scan --remote-curl '<完整curl字符串>' --config /path/to/settings.local.json -o "<输出目录>" [--dept "<部门>"]
```

**交给用户确认前的必做动作**：
1. 若 `manifest.json` 中有 `"needs_vision": true` 的图片凭证（如海外账单截图、支付截图），**先并行读取图片**：
   - 提取外币实付金额填入 `"foreign_amount"`（如 `"US$20.00"`）；
   - 本地纯图片若缺人民币金额/日期，从图中提取填入，并将订单详情类配对截图归入对应主票条目的 `"files"`（`role: "attachment"`），避免重复计行。
2. 向用户展示精简的**待确认表格 + 封面合并预览**，**一次性问清**：
   - 金额、日期、单据总张数是否无误；
   - **是否有替票**（严禁自行猜测替票；仅当用户明确指出“某张按 XX 科目报、实报 YY 元”时，才修改该条目的 `category`、`reimburse_amount` 并设 `"is_substitute": true`）；
   - 若 `dept` 或 `person` 仍为空，顺带确认（不说则留空供打印后手写）。

### 第 2 步：原生矢量合成 PDF + 视觉自检

用户确认后，一条命令内存直出最终打印 PDF 及预览图：

```bash
<RUN> build "<输出目录>/manifest.json" -o "<输出目录>/<报销单文件名>.pdf" \
  [--dept "<部门>"] [--person "<报销人>"] [--date "<YYYY年MM月DD日>"] --preview
```

**交付前自检**：
- 查看 `<输出目录>/preview/page_1.png`（及票据页预览），核实封面文字无压线截断、大写金额防篡改 `×` 号完整、竖版票据已横放且无折叠变形；
- 若本次含 AI 工具科目且配置中定义了 `ai_summary_template`，将终端生成的**线上提报事由草稿**一并附在回复中供用户复制。

## 核心财务与排版规范

详细规则见 [排版与填报规范](references/spec.md)，科目与适配器配置见 [配置说明](references/configuration.md)：

1. **大写防篡改**：合计人民币大写按 `万 仟 佰 拾 元 角 分` 逐位填充，最高有效位前方的空位自动打 `×`，零角零分写全（如 `× 万 × 仟 陆 佰 零 拾 零 元 零 角 零 分`）；右侧分栏最高位数字左邻格填 `￥`。
2. **AI 工具专项列示**：不同 AI 工具**不混并成同一行**，按具体产品拆行并在括号内注明 `工具名称/所属原厂`；海外工具附支付凭证并注明外币实付金额（如 `研发费用/AI工具（Claude Pro/Anthropic，实付US$40.00）`）。
3. **替票差额标注**：替票单独成行；当 `reimburse_amount ≠ invoice_amount` 时，引擎自动在报销内容末尾追加 `（实际发票金额为xxx.xx元）`。
4. **票据顺序零手工改名**：引擎按封面明细行顺序自动编排票据，同行内按 **发票/收据 (`invoice`) → 行程单 (`itinerary`) → 订单/支付截图 (`attachment`)** 排序，无需重命名磁盘文件。
5. **A4 纵向对折 = A5 横向 1:1**：每页均为 A4 纵向（`21 × 29.7 cm`），上下双拼；横向 A5 票面保持 `1:1` 不放大，竖版 A4 行程单或手机长截图自动旋转 90° 横放；单联封面（≤7 行）占上半页并与第 1 张票据共纸省纸，双联封面（8~14 行）独占首页整张 A4。
