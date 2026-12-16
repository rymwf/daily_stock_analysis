# 资讯源与 A 股行业新闻

本地资讯池从指定来源定期或按需抓取新闻。分析时可以直接复用已入库的证据，与已有的按需联网搜索并行使用。

## 能力范围

- 支持配置 RSS / Atom HTTP(S) 资讯源。
- 支持 NewsNow HTTP JSON 源，默认内置财联社热门、雪球热门股票、华尔街见闻快讯、金十数据和格隆汇事件等主流财经源。
- 支持查询内置 RSS/Atom、NewsNow 和 A 股直连模板，并可从模板创建可测试、可启停的资讯源；也可以一键创建全部内置默认源。
- 保存资讯源配置、启用状态、作用域和最近一次拉取状态。
- 拉取条目落库到 `intelligence_items`，保存标题、摘要、URL、来源、发布时间、拉取时间、市场与作用域。
- 同一来源、市场和作用域内按 URL 去重。无 URL 条目使用 `no-url:intel:<hash>` 兜底键。
- 支持 `symbol` / `market` / `sector` 作用域，以及 `cn` / `hk` / `us` / `jp` / `kr` / `tw` / `au` / `global` 市场标记。
- 拉取批处理采用 fail-open：单个源失败不会阻塞其他源或主分析链路。
- 支持 retention 清理，避免资讯池无限增长。

## A 股行业快讯与研报

接口选型参考 [a-stock-data](https://github.com/simonlin1212/a-stock-data) 的快讯和研报示例。DSA 直接请求以下公开 JSON 接口，无需安装该项目或申请 API Key。公开访问可能受限流、格式变动或服务调整影响，不能保证长期免费或数据完整。商业使用、存储和再分发前请核对各提供方授权。

| 模板 ID | `source_type` | 来源和内容 | 关联依据 |
| --- | --- | --- | --- |
| `cls-market-news` | `cls` | 财联社电报 | 主题、板块、A 股代码 |
| `wscn-market-news` | `wscn` | 华尔街见闻 A 股频道 | 关联主题及可识别的股票 |
| `eastmoney-market-news` | `eastmoney` | 东方财富 7×24 快讯 | A 股代码、东方财富 BK 板块代码 |
| `eastmoney-industry-reports` | `eastmoney_reports` | 东方财富行业研报列表 | 行业名称，摘要包含可用的机构和评级 |

四个模板使用固定 URL，源的 `market=cn`、`scope_type=market`，留空 `scope_value`。每次读取最新一页，每源默认 50 条，直连接口最多 100 条。研报取最近 30 天内的第一页，提供原文链接，不下载 PDF。抓取频率和上游分页会影响覆盖率。

### 只抓指定来源

保持 `NEWS_INTEL_AUTO_FETCH_ENABLED=false`，启动 API 服务，在 `/docs` 中按顺序调用以下接口。以财联社为例。

1. 请求 `POST /api/v1/intelligence/sources/templates/cls-market-news`，请求体为 `{"enabled": true}`。记录返回的 `id`。已创建过的源可通过 `GET /api/v1/intelligence/sources?source_type=cls` 查询。
2. 请求 `POST /api/v1/intelligence/sources/{id}/fetch?dry_run=true` 查看 `sample_items`。确认后去掉 `?dry_run=true` 再调用一次，写入本地库。
3. 请求 `GET /api/v1/intelligence/items?market=cn&scope_type=sector&scope_value=半导体` 查询行业，或用 `scope_type=symbol&scope_value=688981` 查询个股。最新一页中没有对应标签时会返回空列表。后续更新只需重新调用单源抓取接口。

样本和条目返回 `industry_tags` 与 `symbols`，缺失时为空列表。直连源的 `published_at` 使用带 `+08:00` 的北京时间，库内以 UTC 比较时效。一篇文章可关联多个板块和股票，各作用域分别保存。`fetched_count` 表示有效文章数，`saved_count` 表示新增关联记录数，可能多于文章数。相同来源、URL 和作用域的重复抓取不会新增记录。

## 检查上游更新与接口健康

在工程根目录、已安装项目依赖且能使用 Git 的环境中运行以下命令。

```bash
python -m scripts.check_cn_intelligence
```

命令会访问 GitHub 和全部四个公开接口，无需开启自动抓取。它不创建数据库、不保存新闻，也不调用模型。两组检查独立执行，单个来源失败时仍会检查其余来源。

- **上游变更**。使用 `git ls-remote` 读取 [a-stock-data](https://github.com/simonlin1212/a-stock-data) 默认分支的最新提交。提交与 `scripts/check_cn_intelligence.py` 中的 `BASELINE` 不同时，下载两个提交对应的 `SKILL.md`，静态对比 `cls_telegraph`、`wallstreetcn_lives`、`eastmoney_global_news`、`eastmoney_industry_reports` 和 `WSCN_LIVES_URL`、`REPORT_API`。只对比这六个定义，忽略注释、文档字符串和排版。检查不会执行上游示例。发现差异时，核对请求参数、签名和字段解析，验证适配器后再手动把基线更新为已审查的完整提交 SHA。
- **接口健康**。每源请求 50 条，复用正式抓取和解析逻辑。输出有效条数、带行业或主题标签的条数、带 A 股关联的条数，以及最新发布时间（UTC）。快讯超过 72 小时、研报超过 14 天未更新，或最新时间超前 15 分钟以上时提示复核。解析丢条、整批没有行业或主题标签、财联社或东财快讯整批没有 A 股关联，也会提示复核。节假日或样本题材分布都可能影响结果。

`OK` 表示通过，`REVIEW` 表示有差异或可疑样本，`FAIL` 表示获取或解析失败、结果为空等。全部通过返回 0，否则返回 1。可在本地复跑以区分偶发网络问题和持续异常。

默认分支上的 GitHub Actions → **Network Smoke** 每周一至周五北京时间 10:00 计划执行，也可手动触发。检查为非阻断步骤，异常会显示在运行摘要和警告中。完整差异随 `network-smoke-logs-<运行编号>` 中的 `cn-intelligence.log` 保留 7 天。

## 安全边界

自定义 URL 会做基础校验：

- 只允许绝对 `http` / `https` URL；
- 禁止 URL 中携带 username/password；
- 禁止 `localhost`、`.local`、回环地址、内网地址、链路本地地址、保留地址、共享地址段和组播地址；
- 解析与拉取阶段显式禁用环境代理（如 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`），避免通过环境代理绕过校验边界；
- 实际连接阶段会再次校验目标主机 DNS 解析结果，避免校验后解析漂移到受限地址；
- 重定向后的最终 URL 也会再次校验；
- 错误消息会脱敏常见 `token` / `key` / `secret` 查询参数。

明确非目标：不做反爬、模拟登录、Cookie 抓取或非授权门户直抓。

## 配置项

```env
NEWS_INTEL_RETENTION_DAYS=30
NEWS_INTEL_FETCH_TIMEOUT_SEC=8
NEWS_INTEL_MAX_ITEMS_PER_SOURCE=50
NEWS_INTEL_AUTO_FETCH_ENABLED=false
NEWSNOW_BASE_URL=https://newsnow.busiyi.world
```

`NEWSNOW_BASE_URL` 用于拼出 `GET {NEWSNOW_BASE_URL}/api/s?id=<source_id>`。

`NEWS_INTEL_AUTO_FETCH_ENABLED` 默认关闭。设为 `true` 后，个股分析、Agent 分析和大盘复盘在读取本地资讯池前会先执行一次 fail-open 自动刷新：缺少内置资讯源时自动创建并启用默认源，已有但禁用的内置默认源会重新启用，然后拉取全部启用源并写入 `intelligence_items`。为避免每只股票重复请求外部站点，运行进程内有 60 分钟冷却；冷却内复用本地库数据。

**外部依赖兼容性说明：**

- **官方项目与部署指南**：https://github.com/qqhann/newsnow
- **当前默认值** `https://newsnow.busiyi.world` 是公开示例实例，**非官方部署**，存在以下风险：
  - 可能因官方维护、限流或停止服务而不可用
  - 不保证稳定性、可靠性或数据准确性，仅用于演示和测试
  - 每个用户都指向同一公开实例，可能遭遇限流
- **生产环境强烈建议**：自建 NewsNow 实例或接入已确认可控的私有/企业部署，以确保稳定性和数据可靠性

**API 契约兼容性核验（部署前必做）：**

- 验证基础可达性和返回格式：
  ```bash
  curl -sS "${NEWSNOW_BASE_URL}/api/s?id=cls-hot" | python -c "import sys, json; data=json.load(sys.stdin); assert isinstance(data, dict) and isinstance(data.get('items'), list); print('OK')"
  ```
- 详细字段兼容性可参考自动化测试：`test_newsnow_source_fetches_json_items`，涵盖 `status`、`id`、`items[].title`、`items[].url`/`mobileUrl`、`items[].pubDate`/`items[].extra.date` 等字段
- **部署实例不在自动化上线保障范围内**；如果依赖公开示例实例，部署前务必在实际生产环境执行上述验证

## API

所有接口位于 `/api/v1/intelligence`。

- `POST /sources`：创建资讯源。
- `GET /sources`：查询资讯源。
- `GET /sources/templates?market=hk`：查询内置资讯源模板。
- `POST /sources/templates/{template_id}`：从内置模板创建资讯源，可覆盖名称、启用状态、作用域和说明。
- `POST /sources/defaults`：一键创建全部内置默认源；接口幂等，已存在的同名源会返回 `created=false`，不会重复插入。默认不传 `enabled` 时以 `false` 创建；如需默认启用可传 `{ "enabled": true }`。
- `POST /sources/test`：测试 payload，不落库。
- `POST /sources/{source_id}/fetch?dry_run=false`：拉取单个源。
- `POST /sources/fetch-enabled`：fail-open 拉取全部启用源。
- `GET /items?scope_type=market&market=cn&days=7`：查询资讯条目。

如果希望在本地 `.env`、Docker 或其他已显式透传环境变量的运行环境中自动完成“建源 -> 拉取 -> 入库 -> 分析消费”，设置：

```env
NEWS_INTEL_AUTO_FETCH_ENABLED=true
```

该开关代表用户明确同意运行时访问已配置的外部 RSS/Atom、NewsNow 和 A 股直连 HTTP 源；默认关闭是为了避免未确认的外部请求、公开 NewsNow 示例实例压力和分析 prompt 输入变化。

> 说明：该开关只有在实际执行进程环境变量中可见时才会生效。仓库默认随带的 `00-daily-analysis.yml` 为 `env` 采用 allowlist 映射策略，未显式列入映射时，即便在仓库 Variables/Secrets 中设置同名变量也不会注入运行环境，因此默认 workflow 中不会自动接收该开关。若要在仓库自带每日分析任务里开启该能力，请在 workflow 中显式添加该变量透传，或改为本地/Docker 直接配置环境变量运行。

## NewsNow 默认源

NewsNow 不是 RSS，而是一个聚合热点平台。DSA 直接按 HTTP API 读取它的 JSON 返回，不需要 MCP：

```text
GET {NEWSNOW_BASE_URL}/api/s?id=cls-hot
```

以下财经源已内置。

- `cls-hot`：财联社热门，偏 A 股和题材热点。
- `xueqiu-hotstock`：雪球热门股票，偏个股关注度。
- `wallstreetcn-quick`：华尔街见闻快讯，偏宏观、商品和市场事件。
- `jin10`：金十数据，偏全球宏观和外盘事件。
- `gelonghui`：格隆汇事件，偏港股和中概股上下文。

如果需要更多国内平台，可以继续通过 `POST /sources` 手动添加 NewsNow 源，`source_type=newsnow`，`url` 填 `https://<your-newsnow>/api/s?id=<source_id>`。如果更偏好 RSS，也可以用 RSSHub 等合规 RSS 源继续按 `source_type=rss` 接入。

## 分析如何使用行业新闻

- 普通分析与 Agent 分析按个股、所属行业或题材、同市场的顺序选取本地证据。各组优先取最新发布的内容，按链接或规范化标题去重，共取最多 6 条，附上来源与链接。时效按 `NEWS_STRATEGY_PROFILE` 与 `NEWS_MAX_AGE_DAYS` 决定，缺少发布时间的记录不会进入分析。
- A 股匹配复用已有基本面数据中的 `industry` 和 `belong_boards` 名称、代码，忽略地域和板块涨跌排名。名称会去除“概念”“板块”等后缀，并将“半导体芯片”归为“半导体”。名称差异、缺少标签或拿不到板块归属都可能导致漏匹配。
- 直连源中，有可识别行业或股票标签的文章仅关联对应行业和股票，其他文章作为市场资讯。指数分析与大盘复盘只读取同市场的市场级资讯。复盘与搜索结果合并时优先保留已搜索到的同链接或同标题新闻。
- 自动刷新由分析触发，定时分析也走同一流程。没有独立轮询或历史补抓任务。单源失败时继续处理其余来源，已有且仍在有效期内的资讯可继续使用。

## 停用与回滚

将 `NEWS_INTEL_AUTO_FETCH_ENABLED` 设为 `false` 并重启进程即可停止自动刷新。已保存的资讯仍可查询，在时效窗口内也会用于分析。成功写入时按 `NEWS_INTEL_RETENTION_DAYS` 清理超过保留期的记录，依据为抓取时间。

接入复用 `intelligence_sources` 和 `intelligence_items`，无需迁移。需要完全恢复接入前状态时，先停用自动刷新，备份数据库后按来源 ID 核对并清理新增的关联记录和源配置，或恢复接入前的备份。
