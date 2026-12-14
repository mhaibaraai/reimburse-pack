# 配置说明

`reimburse-pack` 将所有组织专属信息（财务科目、自动分类规则、AI 工具字典、事由模板与远程发票夹协议）抽离到外部 JSON 配置文件中。公开仓库只提供通用模板 [config.example.json](../assets/config.example.json)。

## 配置文件加载优先级

1. 命令行参数 `--config /path/to/settings.local.json`
2. 环境变量 `REIMBURSE_PACK_CONFIG`
3. 技能根目录下的 `settings.local.json`（已被 `.gitignore` 忽略）
4. 内置通用模板 `assets/config.example.json`

若根目录存在 `user.local.json`（如 `{"dept": "...", "person": "..."}`），其 `dept` 和 `person` 字段会覆盖配置中的 `defaults`。

## 顶层字段

| 字段 | 说明 |
| --- | --- |
| `display` | 科目显示模式：`"path"` 输出完整路径，`"name"` 仅输出最后一级名称 |
| `ai_category` | 识别到 AI 工具但未命中普通规则时的默认科目路径 |
| `ai_summary_template` | 可选，含 `{tools}` 占位符的线上提报事由参考模板；留空则不输出 |
| `defaults` | 可选，封面默认 `dept`（部门）与 `person`（报销人） |
| `categories` | 财务科目列表（`path`、`subject`、`name`，可按需附加内部 `code`） |
| `rules` | 自动分类规则，按先后顺序匹配关键字（`kind`、`keywords`、`category`） |
| `ai_tools` | AI 工具识别字典（`keywords`、`label`） |
| `attachment_keywords` | 判定为行程单/支付截图等附件的文件名或正文关键字 |
| `remote` | 可选，远程发票夹 HTTP 协议配置 |

## 远程发票夹适配器（`remote`）

本地文件夹扫描无需配置 `remote`。如需使用 `scan --remote-curl` 或 `scan --remote-token`，在私有配置中填写 `remote`：

| 字段 | 说明 |
| --- | --- |
| `base_url` | 远程接口基础地址（请替换为真实地址，占位 `.example.invalid` 会被拒绝） |
| `base_pattern` | 可选正则，用于从粘贴的 cURL 中提取基础地址 |
| `auth_header` | 认证请求头名称（默认 `token`） |
| `token` | 可选，直接填写远程接口令牌；与 `token_env` 互斥，必须为不含空白的非空 ASCII 字符串 |
| `token_env` | 可选，存放令牌的进程环境变量名（默认 `REIMBURSE_TOKEN`）；与 `token` 互斥，脚本不自动读取 `.env` |
| `default_headers` | 默认附带的请求头（如 `Content-Type`、`Accept`、租户头等） |
| `allowed_headers` | 从 cURL 中提取时允许透传的请求头白名单 |
| `query_path` | 查询待报销列表的相对路径 |
| `download_path` | 附件下载相对路径模板，支持 `{file_id}` 占位符 |
| `query_payload` | 查询接口的 JSON 请求体；为 `null` 时发 `GET` 请求 |
| `code_field` / `success_code` / `message_field` | 响应状态码校验字段与错误信息字段 |
| `rows_path` | 列表中票据数组在响应 JSON 中的点分路径（支持数组下标，如 `data.rows` 或 `datas.0.rows`） |
| `fields` | 票据与附件字段名映射（`deleted`、`founder`、`title`、`amount`、`bill_time`、`seller`、`memo`、`invoice_files`、`attachment_files`、`file_id`、`file_name`） |

## 安全注意事项

- 不要将真实令牌、Cookie 或公司内部地址提交到版本库；统一写入技能目录外的个人 `settings.local.json`（仓库内 `*.local.json` 已被 `.gitignore` 忽略），并建议设置文件权限为 `600`。
- 避免把含敏感令牌的 cURL 直接留在命令历史中，可通过 `--remote-curl @/tmp/query.curl` 从临时文件读取，用完即删。
