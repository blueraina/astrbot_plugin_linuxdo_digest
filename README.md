# astrbot_plugin_linuxdo_digest

一个面向 AstrBot 的 Linux.do 订阅插件，目标是把“最新帖子抓取 + 兴趣筛选 + AI 摘要 + QQ 主动推送”串成一条完整链路。

## 功能

- 基于 Linux.do 公开 Discourse JSON / RSS 抓取 `latest`
- 可选接入 Reddit subreddit，作为 AI 前沿信息源补充
- 在 AstrBot WebUI 中配置多个“兴趣画像”
- 每个画像可配置可点选的预置关键词、分类、信息源，也可再补充自定义文本、Cron、推送条数
- 每个画像还可配置最低浏览量、最低评论数，用来过滤低热度帖子
- 在多个 QQ / OneBot 会话内分别执行 `/linuxdo bind <画像名>`，可把同一个画像绑定到多个推送目标
- 先按时间窗口、信息源、分类、浏览量/评论数做粗筛，再按“热度 + 兴趣分”综合排序选出待推送帖子
- 关键词负责计算“兴趣等级”，并参与最终排序权重；但默认仍不是硬过滤条件
- AI 负责做“现状 / 评论补充”式结构化摘要
- 支持 Linux.do 情报总览：按发帖时间扫描最近 N 小时新帖，逐帖摘要后再合并相似主题
- 内置去重状态，避免同一条帖子重复推送
- 支持 `/linuxdo run <画像名>` 预览和 `/linuxdo push <画像名>` 立即推送
- 支持 `/linuxdo roundup` 当前会话生成总览，和 `/linuxdo roundup_push` 向绑定目标推送总览
- 支持深度阅读首帖后的前 N 条评论，N 可在 WebUI 的画像里配置
- 定时任务采用“窗口结算”模式：每次只处理上一个结算窗口内活跃的话题，而不是单纯读取当前快照

## 推荐架构

插件分为四层：

1. 抓取层
   - `linuxdo_client.py`
   - 负责请求 `latest.json`、`latest.rss`、`categories.json` 和单帖详情页 `.json`

2. 规则层
   - `scoring.py`
   - 负责信息源/分类匹配、浏览量/评论数粗筛、综合排序与关键词兴趣度计算

3. 摘要层
   - `summarizer.py`
   - 优先调用配置的主摘要模型生成短摘要；主模型超时或不可用时尝试备用摘要模型，仍失败则回退到规则摘要

4. 编排层
   - `main.py`
   - 负责 WebUI 配置解析、QQ 指令、会话绑定、Cron 同步、主动推送与去重状态维护

这种结构的好处是：

- 没有 AI 也能跑，至少能得到规则筛选结果
- AI 不参与抓取与调度，失败时只影响摘要质量，不影响主流程
- 画像通过 WebUI 管，推送目标通过 QQ 会话绑定，管理体验更自然

## 安装

把整个目录复制到 AstrBot 的 `data/plugins/astrbot_plugin_linuxdo_digest/` 下，然后在 WebUI 中重载插件。

## WebUI 配置建议

先在插件配置里创建一个或多个画像，例如：

- `name`: `tech_watch`
- `keyword_presets`: 选择 `api`, `插件`, `onebot`, `风控`
- `keywords`: `astrbot`
- `category_presets`: 选择 `develop`, `resource`
- `source_presets`: 选择 `linuxdo`；需要 Reddit 时，在该画像里同时选择 `reddit`
- `reddit_subreddits`: 仅该画像选择 Reddit 时生效，每行一个 subreddit
- `comment_read_count`: `3`
- `bulk_enabled`: 如需自动推送情报总览则开启
- `bulk_window_hours`: `6`
- `bulk_max_scan_topics`: `100`
- `bulk_comment_read_count`: `5`
- `min_views`: `500`
- `min_reply_count`: `10`
- `cron`: `0 */4 * * *`

然后在目标 QQ 会话里执行：

```text
/linuxdo bind tech_watch
```

如果要推送到多个群，在每个目标群里都执行一次同样的命令即可。后续该画像会只生成同一份摘要，并发送到所有已绑定会话。

## 指令

```text
/linuxdo list
/linuxdo bind <画像名>
/linuxdo unbind <画像名>
/linuxdo run <画像名>
/linuxdo push <画像名>
/linuxdo roundup [画像名] [小时数]
/linuxdo roundup_push [画像名] [小时数]
/linuxdo status <画像名>
/linuxdo session
/linuxdo check
/linuxdo sync
```

说明：

- `run` 是当前会话预览，不写入已推送历史
- `bind` 会把当前会话追加到画像的推送目标列表；不会覆盖已经绑定的其它群
- `unbind` 只会把当前会话从画像的推送目标列表中移除
- `push` 会向画像绑定的所有会话主动发送同一份摘要，并写入去重历史；当前会按“前 1 小时窗口”立刻结算一次
- `roundup` 会在当前会话生成最近 N 小时 Linux.do 情报总览，不写入去重历史；参数顺序可写 `/linuxdo roundup tech_watch 6` 或 `/linuxdo roundup 6 tech_watch`
- `roundup_push` 会把最近 N 小时 Linux.do 情报总览推送到画像绑定的所有会话，并写入去重历史
- `check` 用于检查 AstrBot 所在机器能否访问 Linux.do，并抽查已配置 Reddit 的画像
- `sync` 会根据 WebUI 最新配置重建插件自己的 Cron 任务
- 画像里的 `comment_read_count` 表示在首帖之外额外阅读前多少条评论，`0` 表示只读首帖
- 画像里的 `min_views` 和 `min_reply_count` 是“或”关系：浏览量达标，或者评论数达标，就会保留候选；都为 `0` 表示不限制
- 画像里的 `source_presets` 用来控制该画像处理哪些来源。Reddit 的 subreddit、排序方式、最低分数、最低评论数也都在画像内配置
- 自动定时推送现在会记录每个画像的“窗口起点”，到达下次触发时间时统一结算这个窗口里的帖子
- 每次窗口结算会先按 `热度分 + 兴趣分 * 2` 排序，再取 `max_push_items` 指定的前几条做深度阅读和推送
- 情报总览只处理 Linux.do，读取 `/new.json` 并按 `created_at` 发帖时间落入窗口的新帖；会先逐帖摘要，再让模型合并相似主题，最后按兴趣等级输出简短列表
- 情报总览自动推送由 `bulk_enabled`、`bulk_cron`、`bulk_window_hours` 控制，输出条数由 `bulk_max_items` 控制，逐帖评论读取数由 `bulk_comment_read_count` 控制
- `bulk_max_scan_topics` 是 JSON 模式下的最大扫描上限；如果 Linux.do JSON 被拦截并回退到 RSS，RSS feed 通常只返回约 30 条，实际扫描数会受上游 RSS 限制

现在 WebUI 里的兴趣画像采用“预置可点选 + 自定义补充”的混合方式：

- `keyword_presets` / `category_presets`：直接点选
- `keywords` / `categories`：补充预置里没有的自定义值

## 注意事项

- 该插件默认面向支持主动消息的 QQ / OneBot v11 场景
- Linux.do 对请求头和访问频率较敏感，插件默认使用正常 `User-Agent`，并且只走 `GET`
- 如果 AstrBot 所在机器无法直连 Linux.do，可在插件配置中设置 `proxy_url`，或使用 `HTTPS_PROXY` 环境变量
- 已安装 `curl_cffi` 时，可把 `request_backend` 保持为默认 `auto`。插件会优先用 `curl_cffi` 模拟浏览器指纹请求 Linux.do 和 Reddit 的 JSON；如果 Linux.do JSON 超时或被拦截，会继续回退到 RSS
- 给某个画像开启 Reddit 后，建议先从少量高信号 subreddit 开始，例如 `LocalLLaMA`、`MachineLearning`、`OpenAI`、`ClaudeAI`，并给该画像配置更严格的关键词和排除词
- 如果 Reddit 匿名 JSON 持续 `403`，在 Reddit 创建 app 后填写顶层 `reddit_oauth_client_id` 和 `reddit_oauth_client_secret`，插件会优先走 `oauth.reddit.com`
- 如果公开 JSON 接口持续 `403`，可在 WebUI 的插件顶层配置里填写 `cookie`。直接粘贴浏览器中 `linux.do` 的完整 Cookie 字符串即可，插件会把它作为请求头发送
- 如果 `categories.json`、`latest.json` 持续出现 `403`，可把 `content_source_mode` 切到 `rss_only`，这样插件会直接使用 `latest.rss`，不再依赖 JSON 接口
- `cookie` 比单纯切 `rss_only` 更适合你现在这种要用浏览量、评论数做热度排序的场景，因为 RSS 通常拿不到完整热度字段
- 如果日志停在 `linuxdo summarizer resolved ...` 后面没有下文，通常是当前聊天模型卡在摘要阶段。可调低 `summary_timeout_seconds`；超时后会先尝试备用摘要模型，仍失败才回退到规则摘要继续推送
- `enable_message_emoji` 默认开启，会给摘要推送加上少量 emoji，方便在 QQ 里快速区分标题、兴趣度、摘要、原因和链接
- `job_reconcile_seconds` 默认是 `60` 秒。你在 WebUI 里改画像、绑定、Cron 后，插件会在这个周期内自动检测并重建定时任务，不必每次手动 `/linuxdo sync`
- 开启 `debug` 后，日志里会显示抓取、筛选、摘要各阶段的进度，便于判断是接口被拦，还是卡在摘要模型
- 如果你修改了 WebUI 画像配置，建议执行一次 `/linuxdo sync` 或在 WebUI 中重载插件
- 当前推送样式改成了更适合 QQ 阅读的分段式文案：标题、兴趣等级、现状、评论补充、链接
