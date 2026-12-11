# CommenTasks Scripts

## 人工排除的作品

`platform_sync.py` 中的两份名单分别控制入库与榜单展示，均按平台和 `dramaId` 区分：

- `DRAMA_EXCLUSIONS`：禁止进入活跃剧库、ongoing、待补队列和 CV 统计；即使旧源库或缓存残留，也不计入 CV 榜。
- `RANK_EXCLUSIONS`：独立控制哪些条目不在普通榜单中展示；不会因禁止入库而自动加入。

两平台统一遵循：被禁止入库的内容上榜时保留条目、平台榜单数值及原始名次，
进入 ongoing 时移除，也不进入 info 源库、待补队列或 CV 统计。当前两平台的
`RANK_EXCLUSIONS` 均为空；入库排除本身不会删除榜位，下架归档仍按独立规则处理。
例如猫耳《重创星纪元》（`94604`）和漫播两个翻唱合集（`1896908912553099327`、
`2281413604869669104`）都只禁止入库。榜单缓存可以保留其标题、封面与指标，
不绑定主役 CV；两平台榜单发布及趋势记录复用抓榜时保存的名次，不因其他条目被过滤而重新编号。
禁止入库条目的旧 `maincvs` 会在公共清理/发布路径清空，普通抓榜、`--only-danmaku`、
弹幕修复及直接发布都适用；榜单条目、指标和原始名次保持不变。

名单本身不执行历史数据清理；禁止入库的内容也不应因此写入下架归档。

## 本地服务器运行与旧 Upstash 数据归档

每日、每周更新由本地服务器运行 `run_daily_update.ps1` 和
`run_weekly_cv_update.ps1`。本仓库不使用 GitHub Actions；运行记录见
<http://192.168.0.22:8765/>。

猫耳请求遇到连接异常或 HTTP 408、429、500、502、503、504 时，会指数退避，
最多重试 3 次（含首次共 4 次），并在日志中记录错误和等待时间。重试耗尽仍会
保存本地进度并退出失败，周更后续榜单不会发布；403 的独立复核和 418 的退避
处理保持原有规则。更新代码后可重新运行 `run_weekly_cv_update.ps1` 补跑本周任务；
其 `--refresh-all` 会重新抓取全量播放量。

仅备份七个退役的 info v1 / 普通、CV、巅峰聚合趋势 String：

```powershell
python backup_retired_upstash.py --env-file F:/VSProjects/PersonalDramaDatabase/.env
```

需要 Python 3.10+，仅使用标准库。环境变量优先于 `.env`。
工具只读云端，将原始 UTF-8 内容、SHA-256、字节数、TTL 和端点指纹保存到
`recovery_backups/upstash-retired/<UTC时间戳>/`，并验证远端内容在备份期间没有变化。
缺失 key、异常类型、损坏 JSON 或写入失败时，不会生成可恢复的完整归档。

每份备份内生成独立的 `restore_retired_upstash.py`；恢复脚本、数据及核验记录
均被 `.gitignore` 忽略，仅在本机保留。保存整个备份目录，不能只复制恢复脚本。
进入所选备份目录后运行：

```powershell
python restore_retired_upstash.py --env-file F:/VSProjects/PersonalDramaDatabase/.env --dry-run
python restore_retired_upstash.py --env-file F:/VSProjects/PersonalDramaDatabase/.env --apply
```

默认 dry-run，不写入云端。恢复前校验全部文件及目标端点；仅用 `SET NX` 恢复
不存在的 key，相同内容及兼容 TTL 跳过，冲突立即停止，不覆盖现有数据。
永久 key 保持永久；正 TTL 从备份记录的剩余秒数重新计时。
中断后可重复运行。回退只恢复七个旧 key，不修改 v2、公共 key、归档 key 或
`ranks:meta`，当前程序继续使用 v2。此工具不提供云端删除或程序版本回退功能。

验证工具：`python -B -m unittest test_backup_retired_upstash test_upstash_v2`。

### 每日分集弹幕明细

`run_daily_update.ps1` 自动启用明细日志。主 `.log` 继续记录全剧付费 UID 汇总，
分集明细追加到 `logs/danmaku-details-YYYY-MM-DD.jsonl`，日期与本次每日主日志的
服务器当地日期一致；同一每日任务的采集和后续修复共用运行 ID。行内时间为 UTC。
明细文件留在本地，不发布到 Redis，也不写入已有榜单或趋势结构。

每行固定九个字段：

| 字段 | 含义 |
|---|---|
| `time` | 本条记录的 UTC 时间 |
| `run_id` | 每日任务运行 ID，主日志中可搜索 `[details]` 找到 |
| `platform` | `missevan` 或 `manbo` |
| `drama_id` | 剧集 ID，字符串 |
| `episode_id` | 声音 / 分集 ID，字符串 |
| `episode_title` | 现有详情响应中的分集标题；接口缺少标题时为空 |
| `attempt` | 本运行内该分集第几次统计尝试，从 1 开始，后续修复接续编号 |
| `fetched_count` | 本次分集统计得到的弹幕条数；没有取得有效响应时为 `null`，有效空响应为 `0` |
| `complete` | 本次接口 / 分页是否采集完成，布尔值 |

- 两平台均复用原有请求，不补抓分集详情、不判断溢出、不统计或记录集内 UID 数。
- 猫耳按有效 XML 的 `<d>` 节点计数；`complete=true` 不表示拿到平台全部历史弹幕。
- 漫播将分页条数按分集合计；部分分页失败时记录已抓条数及 `complete=false`。
  重试复用成功分页，记录的是该次统计累计的有效条数，替换短页不重复计数。
- `attempt` 指一次分集统计尝试，不是单个 HTTP 请求的内部重试次数。
  本次完全复用缓存而没有请求的分集不会重复写一行；尚未取得分集列表时不能生成逐集记录。
- 写入使用进程内锁，逐行落盘。写入失败会在主日志警告并停止该进程的明细写入，采集与发布继续。
- 不保存弹幕正文和 UID 清单，不自动删除历史日志。

日志网页新增“分集弹幕明细”，按日期文件、平台、剧集 ID、分集 ID、运行 ID 和完整状态筛选，
每页 100 条，按需翻页；不会随主日志每 5 秒刷新而重复加载明细。
“下载当日完整 JSONL”下载所选日期全部记录，不受筛选条件和 200 KB 展示上限限制。
主日志也增加“下载完整主日志”；原有尾部预览及 `/raw` 继续保留。
更新日志服务代码后需重启 `log_status_server.py` 才能使用新页面。

单独运行 Python 抓榜脚本时，默认关闭明细；可设置 `DRAMA_DANMAKU_DETAIL_LOG=1` 启用。
可选环境变量 `DRAMA_DANMAKU_LOG_DIR`、`DRAMA_DANMAKU_LOG_DATE`、`DRAMA_DANMAKU_RUN_ID`
分别指定目录、文件日期和运行 ID；未指定时使用本项目 `logs/`、UTC 日期和新生成的运行 ID。

### 普通趋势的付费集数

`fetch_rank_data.py` 在猫耳、漫播的每日采集中记录 `PaidEpisodesCount`（大小写固定）。
该字段写入 `ranks:latest` 的 `{platform}.dramas.{dramaId}.PaidEpisodesCount`，以及
`ranks:trend:{platform}:v2` 对应剧目 Hash field 的
`samples.{YYYY-MM-DD}.metrics.PaidEpisodesCount`，均为可选的新增字段，不调整 key、版本或原有指标。

- 数值为按声音/分集 ID 去重的付费集数，沿用弹幕采集的付费及会员判定；与弹幕 UID 数无关。
- 趋势中 `0` 表示已取得分集列表且没有付费集；`null` 或字段缺失表示没有可用的本轮观测，消费端不能据此判定零集。
- 日更取得新播放量而付费分集 ID 无法完整统计时，最新榜单和当天趋势的付费集数均记为 `null`。
- 复用现有详情及弹幕请求；跳过弹幕时，有效详情分集列表仍会更新集数。
- 猫耳日更的 `soundId` 备用查询只取播放量。付费集数以 `dramaId` 返回的分集列表为准，包括明确空列表对应的 `0`。
- 仅从新采样开始记录，不回填历史日期。弹幕失败不会清空已取得的集数；后续弹幕修复保留该字段。
- 猫耳仅刷新弹幕和弹幕修复遇到分集列表缺失或付费状态未知时会重试。确认没有付费分集时，弹幕 UID 数记为 `0`。
- 猫耳日更首轮缺少可用付费分集信息时，本轮弹幕直接记为缺测。仅刷新弹幕时，分集状态未知会保留上次已确认的付费集数。
- 每日入口与参数不变。服务器同步本次代码后，下次 `run_daily_update.ps1` 自动采集并发布。

这个仓库现在把数据维护拆成了 3 段：

1. 更新源库和 `missevan&manbo-cvid-map.json`
2. 更新两个播放量库
3. 根据源库和播放量库重建 SQLite

脚本之间默认不会自动串行调用，方便手动控制和断点续跑。

## 主要文件

- `missevan-drama-info.json`
  猫耳源库（含 `author`）
- `manbo-drama-info.json`
  漫播源库（含 `author`）
- `missevan-watch-counts.json`
  猫耳播放量缓存
- `manbo-watch-counts.json`
  漫播播放量缓存
- `missevan&manbo-cvid-map.json`
  双平台统一 CVID / alias 映射
- `DramasByCV.sqlite`
  最终聚合库

## GUI

脚本：`commen_tasks_gui.py`

用途：

- 提供桌面版操作入口，集中执行源库更新、播放量刷新、SQLite 重建和出图
- 提供 SQLite 浏览页，可分页查看表数据、做筛选，并执行只读 SQL

依赖：

```powershell
python -m pip install PySide6
```

运行：

```powershell
python commen_tasks_gui.py
```

说明：

- GUI 当前使用 `PySide6`
- 默认会根据系统 DPI 自动选择合适的界面缩放
- 也可以在 GUI 里手动切换 `100% / 125% / 150% / 175% / 200% / 自动`
- SQLite 页只允许执行 `SELECT` / `WITH` 开头的只读 SQL

## 更新系列信息

脚本：`update_series_info.py`；GUI「批处理」区域的「更新系列」执行完整更新。

```powershell
python update_series_info.py --dry-run
python update_series_info.py
```

读取 `.env` 中的 `UPSTASH_REDIS_REST_URL` 和 `UPSTASH_REDIS_REST_TOKEN`，环境变量优先。
使用项目已有的 `requests` 依赖，无需新增依赖；需要 Python 3.10+。
每次从远端下载 `drama:series-info:v1`、`manbo:info:v2`、`missevan:info:v2`。
同平台、基础标题和类型相同且主役 CV ID 有交集时归类，允许通过 CV 连锁关联，保留日语版等版本标识。
新建系列至少两部且包含分季、分册或番外等标记；「全一季」不能单独触发新建。
旧成员及 info 中缺失的 ID 保留，只迁移已确认的「全职高手」「君有疾否」重复项到对应的「广播剧」系列。
跨平台同名保留原名；同平台多个系列按类别或 CV 姓名区分，歧义或缺少 CV ID 时记录提示。

`--dry-run` 只预览，无写入。默认更新使用 CAS 防止覆盖远端并发修改，上传校验后原子同步
`drama-series-info.json`；不会覆盖本地平台 info，也不会重建 SQLite 或榜单。
原始远端快照保存在 `recovery_backups/series-info/<UTC时间戳>/`，旧本地系列文件使用现有备份工具保存。
无变化时不重复上传；网络、校验或保存失败返回非零退出码，若远端已更新但本地保存失败会明确提示。

## 1. 追加猫耳 ID

脚本：`append_missevan_ids.py`

用途：

- 追加或刷新指定猫耳 `dramaId`
- 更新 `missevan-drama-info.json`
- 同步写入剧目 `author`
- 更新 `missevan-watch-counts.json`
- 仅对本次追加剧集涉及到的主役 CV 保守更新 `missevan&manbo-cvid-map.json`
- 不更新 SQLite

用法：

```powershell
python append_missevan_ids.py <drama_id> [<drama_id> ...]
```

示例：

```powershell
python append_missevan_ids.py 92701
python append_missevan_ids.py 87590 91872 88696
```

说明：

- `cvid map updated` 表示这次涉及到的 CV 已在 map 中，但补充了平台 ID 或 alias
- `cvid map created` 表示这次涉及到的 CV 在 map 中没有唯一命中，因此新建了记录
- `cvid map unchanged` 表示这次涉及到的 CV 早就在 map 中，且平台 ID 已匹配，所以没有做任何改动
- append 只会观察这次追加的 `dramaId` 所涉及到的猫耳主役 CV，不会再扫漫播整库
- 如果 `cvid-map` 里出现多条可能命中的记录，脚本不会自动合并，只会在输出里提示 `ambiguous`
- 猫耳请求自带限频和 `418` 退避

猫耳信息刷新会校验详情及每条预告、首集响应中的 `info.drama.id`；缺失或与目标 ID 不符时
停止并保存已完成进度，不采纳错误响应。所有预告与首集的 `main=1` CV 按 CV ID 合并去重，
预告已满两人也会核对首集；同一声音详情在本次刷新中只请求一次。人工主役覆盖规则继续生效，
简介兜底只使用已校验剧集详情中列出的 soundId，避免把其他剧的简介主役写入当前记录。
简介中的角色名和 CV 名必须含有 Unicode 字母或数字；纯装饰符号不占候选名额，
也不会进入搜索、CV 映射或虚拟 ID 分配流程。姓名中附带的装饰符号保持原样。
带编号的前采、后采不会被当作正剧首集，也不会用于推断首集月份。

猫耳 metadata 连续四次 HTTP 403 后保留活跃记录。开启播放量刷新时，按下文的
猫耳备用规则尝试更新播放量。

## 2. 追加漫播 ID

脚本：`append_manbo_ids.py`

用途：

- 追加或刷新指定漫播 `dramaId`
- 更新 `manbo-drama-info.json`
- 同步写入剧目 `author`
- 更新 `manbo-watch-counts.json`
- 仅对本次追加剧集涉及到的主役 CV 保守更新 `missevan&manbo-cvid-map.json`
- 不更新 SQLite

用法：

```powershell
python append_manbo_ids.py <drama_id> [<drama_id> ...]
```

示例：

```powershell
python append_manbo_ids.py 2195128381907927121
python append_manbo_ids.py 2067945724439429338 2118896513449984153
```

说明：

- `cvid map updated` 表示这次涉及到的 CV 已在 map 中，但补充了平台 ID 或 alias
- `cvid map created` 表示这次涉及到的 CV 在 map 中没有唯一命中，因此新建了记录
- `cvid map unchanged` 表示这次涉及到的 CV 早就在 map 中，且平台 ID 已匹配，所以没有做任何改动
- append 只会观察这次追加的 `dramaId` 所涉及到的漫播主役 CV，不会再扫猫耳整库
- 如果 `cvid-map` 里出现多条可能命中的记录，脚本不会自动合并，只会在输出里提示 `ambiguous`

漫播主役刷新优先级：人工覆盖（包括人工“主役未知”）优先；其次读取 `cvPerformMainRespList`，
仅保留 `dramaRoleType=2` 且有有效 CV ID 的演员，排除旁白、报幕和画外音，按 ID 去重，保留列表顺序且不限制人数。
该字段缺失、为空或过滤后没有有效演员时，完整保留已有主役的姓名、昵称、角色及平台 ID；
没有已有主役的新剧暂用 `cvRespList` 中前两位非旁白演员，全年龄剧也只取两位。
只有新剧的旧列表兜底仍可使用下述简介补全；有效主役列表及保留的旧主役不再被简介增补。
剧集记录的 `mainCvSource` 为 `manual` / `api_main` / `preserved` / `legacy`，
`mainCvReviewRequired` 标记是否因接口主役列表不可用而待查。

待查剧集 ID 存在独立的 Redis Set `manbo:cv:review:pending`，可用
`SMEMBERS manbo:cv:review:pending` 查看。首次出现待查记录时自动创建，无重复 ID；
后续刷新命中人工覆盖或有效主役列表后自动移出。剧库与队列在统一 info 发布路径中通过同一 Lua/CAS
原子更新，未刷新、未记录待查状态的旧记录不影响队列；仅本地刷新不会写远端队列。
每周播放量刷新不请求额外的 CV 接口，也不重新选择主役。

新剧使用旧列表兜底且主役不足时，从当前剧集简介的配音表或“CV（角色）等精彩演绎”中补齐，排除旁白和制作人员。
先按 CV map 的规范名、别名唯一匹配；未匹配到平台 ID 时先搜索漫播账号，再搜索猫耳 CV，仅采用唯一的同名结果。
`append_manbo_ids.py` 在漫播 ID 未命中时分配 `340000–349999` 的内部虚拟 ID；即使已有猫耳 ID，也为漫播独立补缺，
不生成额外的猫耳虚拟 ID。猫耳 ID 单独保存在 `mainCvMissevanIds`，主役姓名、角色和 ID 数组保持对齐。
漫播注册表为 `cvid:generated:{manbo}`，通过 Redis Lua 原子占号，以规范名复用 ID，并在启动时检查已有 map/源库占用。
CV map 的 `manboIdSource` 区分 `generated` / `platform`；虚拟 ID 不用于平台详情、头像请求或外部账号链接。
新剧的简介兜底搜索唯一命中真实漫播 ID 后记录 `upgrade:<旧ID>`，迁移源库全部引用；
已有主役在接口主役列表不可用时保持原样，不执行简介搜索或虚拟 ID 升级。
中断后下次 append 会继续迁移已确认的替换。
每次 append 仅重放刷新前后仍有旧 ID 引用的历史替换，并加入本次发现的升级候选；远端未确认时停止源库迁移和上传。
已无旧 ID 引用的完成记录继续保留在注册表中，其真实 CV 后来从 map 删除也不会阻断无关刷新。
升级需要合并已有身份时保留规范名、别名和备注；猫耳身份冲突时停止自动合并。编辑器不能绕过注册表修改虚拟身份。
纯解析调用未注入分配器时仍允许姓名记录及空 ID，供只读验证使用；映射更新、CV 榜和 SQLite 聚合继续兼容旧数据。
人工“主役未知”和指定主役覆盖优先，平台搜索失败会报错，不将请求失败当成搜索未命中。

## 3. 刷新播放量库

脚本：`refresh_watch_counts.py`

用途：

- 更新双平台 watchcount 缓存
- 复用详情响应更新 info 中的封面、付费、会员和 `soundIds`
- 使用 `--refresh-all` 时，对所有 `createTime` 为空的活跃剧集尝试补全；漫播复用详情响应，猫耳仅在需要时追加分集详情请求
- 双平台暂停自动归档，过去已归档的作品继续留在归档库
- 不更新 SQLite

缓存规则：

- 如果某条 `fetched_at` 距当前不足 1 小时，则跳过
- 适合猫耳触发 `418` 后断点继续
- 猫耳 HTTP 403、漫播响应 `code=400` 且 `msg=作品已下架` 时按 30/60/120 秒延迟重试；包含首次请求共 4 次
- 猫耳主查询和备用查询均未取得播放量时，记录失败并继续下一部作品；触发 HTTP 418 时中断
- 历史只写入本轮成功取得的播放量，latest 保留未刷新作品的原播放量和抓取时间
- 本地暂存尚未确认发布的播放量。发布失败后重跑，即使命中缓存也按原采样日期补发；同一作品每天只保留一个历史点
- 猫耳备用查询仅适用于 2026-12-10 远端活跃库快照内且当前仍在活跃库的作品，ID 固定在 `missevan-watchcount-fallback-ids.json`
- 猫耳 dramaId 查询失败时，按活跃记录中 `soundIds` 的顺序最多取前三个调用 `getdramabysound`，采用首个剧集 ID 匹配且有效的 `info.drama.view_count`
- 命中这些状态的作品进入延迟队列，首轮继续抓取其他作品

远端 Upstash 播放量存储：

- `missevan:watchcount:latest` / `manbo:watchcount:latest`：当前最新快照
- `missevan:watchcount:history` / `manbo:watchcount:history`：Redis Hash，field 为 dramaId，value 保存 `name`、`points` 和可选的 `fetched_at_by_date`。补发时以同日采样时间判定新旧，时间完全相同时沿用已发布的样本。历史旧点缺少时间且无法用 latest 确认采样顺序时，跨日补发保留已有点。
- `{platform}:info:archive:v1`：已归档 info 记录
- `{platform}:watchcount:archive:v1`：归档时的 latest 和 history points
- 发布时先严格读取 latest/history，再通过 Lua/CAS 原子更新 latest 与受影响的 history field；每条 history 最多保留最近 32 点
- history 缺失、损坏或发生并发修改时任务失败并重试，不从日期快照或 index 重建

常规任务只使用上述播放量键，不读取、写入或清理已退役的 `{platform}:watchcount:YYYY-MM-DD` 和 index。日期键可在完整备份并校验后删除；`history`、`latest` 和 `archive:v1` 必须保留。

旧日期键的本地备份放在 `recovery_backups/watchcount-dates/<UTC时间戳>/`，包含原始 JSON、TTL、SHA-256、端点指纹及删除核验记录，另有 ZIP 和对应的 SHA-256 文件。整个目录被 Git 忽略，须一并保存；一次性维护、恢复脚本及其测试已移除。旧 `watchcount:index` 不在本次日期键清理范围内。

清理已确认的非目标剧集时先预检，再显式应用；命令不会修改当前 CV 排名或 CV trend：

```powershell
python sync_new_drama_ids.py --purge-non-target-records
python sync_new_drama_ids.py --purge-non-target-records --apply
```

清理会为所有待改写远端键生成 `recovery_backups` 备份，并在目标集合、远端版本或 CV 资源摘要不符合预期时停止。

入库屏蔽规则集中在 `platform_sync.py`：`DRAMA_EXCLUSIONS` 按平台剧目 ID 拦截；
`MANBO_PRODUCER_BLOCKLIST` 按漫播出品账号 ID 或名称拦截（当前包含“新声社”，账号 `3509860831285`）。
漫播 ongoing 根据列表中的上传账号/出品信息过滤，metadata 入库前再次检查详情的 `ownerResp`、`ownerId` 和出品署名。
详情命中出品方屏蔽后，append 会将明确拒绝的 ID 传入 CAS 合并发布，删除远端旧 info；普通详情失败或本地记录缺失不会触发远端删除。
该规则用于入库，不改变独立的官方榜单展示策略。

Info v2、普通榜及其 trend v2、CV 榜及其 trend v3 现为权威数据：正文与 Meta 使用 CAS 原子发布，冲突会重试，发布或校验失败会使任务失败。运行时不会读取或更新已退役的 info/trend/watchcount key；退役数据的人工回滚副本保存在本地 `recovery_backups`，不作为运行时依赖。

用法：

```powershell
python refresh_watch_counts.py
python refresh_watch_counts.py --platform missevan
python refresh_watch_counts.py --platform manbo
python refresh_watch_counts.py --missevan 86686
python refresh_watch_counts.py --manbo 2195128381907927121
python refresh_watch_counts.py --missevan 86686 87590
python refresh_watch_counts.py --manbo 2195128381907927121 2067945724439429338
python refresh_watch_counts.py --refresh-all
```

说明：

- `--platform all` 是默认值
- `--missevan` 和 `--manbo` 可以直接指定一个或多个 `dramaId`
- 只要传了 `--missevan` 或 `--manbo`，脚本就只刷新你指定的 ID，不会再跑全量
- `--refresh-all` 只绕过一小时 `fetched_at` 缓存；`--force` 仍只控制刷新前是否强制拉取远端 latest
- `--refresh-all` 找到的 `createTime` 会和其他 info 观察字段一起 CAS 上传到 info v2 并回读；没有正剧分集时保持为空
- 猫耳可选分集补抓发生 403、404 或网络错误时记录为仍为空并继续；只有 418 维持中断任务的限流语义
- info v2 CAS 重试会重新检查 `createTime`，并发任务已补入的非空值不会被本次观察值覆盖
- 猫耳命中 `418` 时会先保存已完成进度，再退出
- CV 榜遇到显式 `view_count: null` 时保留该剧，并按播放量 0 计入本次汇总；完全缺失 watchcount 条目的剧目仍跳过

### 3.1 生成 7 天 / 4 周播放增量榜

脚本：`build_weekly_growth_ranks.py`

该脚本只读取 `missevan:watchcount:history`、`manbo:watchcount:history` 和两份 info v2，生成双平台 7 天及 4 周增量 Top 50。结果覆盖本地 `ranks-weekly-growth.json` 和远端 `ranks:weekly-growth:latest`，不保留历史榜单。顶层的 `missevanDramaCount`、`manboDramaCount` 按两份 info v2 中带有效 `dramaId` 的剧集总数计算，与 CV 榜口径一致。

```powershell
python build_weekly_growth_ranks.py
python build_weekly_growth_ranks.py --no-upload
python build_weekly_growth_ranks.py --expected-end-date 2026-08-28
```

统计规则：

- 基线分别为结束日前 7 天和 28 天，允许前后 1 天；精确日期优先，同距时优先较早日期
- 缺少基线且 `createTime` 为空，或创建月属于结束月/前一个自然月时，按新剧从 0 计算
- 旧剧缺少基线、零增长、负增长以及缺少 info v2 记录的剧目不入榜
- 排序为增量降序、当前播放量降序、数字 `dramaId` 升序
- GUI“榜单数据”区域的“重算 7天/4周增量榜”直接按远端 history 重算，不先抓取播放量

### 3.2 生成 CV 作品总数榜（按系列）

`build_cv_ranks.py` 同时生成播放量榜和作品总数榜，随现有周更任务一起发布，无需增加调度步骤。

```powershell
python build_cv_ranks.py
python build_cv_ranks.py --no-upload
```

`--no-upload` 仍读取远端输入，只生成本地结果。每次额外读取并校验 `drama:series-info:v1`；
系列表缺失、为空、结构异常、读取失败或同平台同一作品归属多个系列时，构建失败，保留原榜单。
周更遇到此类错误会跳过后续增量榜及发布完成 Meta 步骤。

统计规则：

- 猫耳、漫播分别保留名次不超过 30 的全部 CV。按系列数降序排序，相同系列数显示相同名次，
  下一名跳过并列人数，例如 `1、2、2、4、5、5、7`；同名次内按 CV 规范名升序展示。
  第 30 名的全部并列 CV 均保留，因此榜单可能超过 30 人；不足 30 人时输出全部。
- 免费、付费、会员作品全部参与，缺少或空播放量不影响作品数；复用现有主役解析、CV 名称统一与入库排除规则。
- 按系列表成员关系去重：同一 CV 参与同系列任一季计 1 部；未归系列的作品按 `dramaId` 各计 1 部，不按标题猜测合并。
- 只遍历活跃 info v2。已归档作品即使仍在系列表中也不计数；系列全部归档时不计，部分归档时只保留活跃季及其实际主役。
- 重复剧目或主役、别名映射到同一 CV 后不重复计数；周更只读取系列表，不自动更新系列关系。

本地 `ranks-cv.json` 与远端 `ranks:cv:latest` 的 Payload 版本升至 4，新增
`seriesCountRankings.missevan` / `seriesCountRankings.manbo`。榜单项包含 `rank`、`cvName`、
`avatar`、`seriesCount` 和 `works`；每项作品明细包含 `seriesKey`、`title`、`dramaIds`。
已归系列的 `seriesKey` 使用系列表原始键，单部作品使用 `{platform}:drama:{dramaId}`；
`dramaIds` 仅列该 CV 实际参与的活跃作品，按数字 ID 升序排列；作品明细按标题、系列标识升序排列。
新分项随完整 CV Payload 原子发布并回读校验，沿用 `cv` 发布元数据，仅保留最新榜单，
不新增作品数趋势；现有 `rankings`、`paidRankings` 和播放量趋势的统计含义保持不变。

`seriesCountMeta.missevan` / `seriesCountMeta.manbo` 分别记录作品数分项的独立标记：

- `generated_at` 为本次作品数统计的生成时间（UTC），不受播放量快照或 `--date` 影响。
- `sourceVersions` 记录对应平台 info v2、`cvid-map:v1` 和 `drama:series-info:v1` 的内容版本，
  以 Redis key 为键、`sha256:<摘要>` 为值。摘要对实际输入按键排序、保留 Unicode、无额外空白的
  JSON 编码计算；不是远端 Meta 中针对原始字节的 `contentSha1`，也不代表来源更新时间。
- 顶层 `date` / `generated_at` 继续沿用播放量采样日期逻辑，CV 播放量趋势仍使用这两个字段。
  `ranks:meta.cv.resources["ranks:cv:latest"].updatedAt` 取原播放量时间与各作品数分项生成时间的较晚者，
  反映完整资源的更新；CAS 原子发布及回读校验保持不变。

#### 双平台汇总与搭档榜

每次运行 `build_cv_ranks.py` 都会生成新的 UUID `publicationId`，写入本地及远端
`ranks:cv:latest` 顶层、两个平台的当期 CV 趋势样本，以及 `ranks:trend:cv:v3`
的 `__meta__`。同一采样时间重发也使用新标识；历史样本保留原有标识，旧样本不补填。
榜单和趋势沿用各自的 CAS 原子发布，网页端须等同批次的趋势及所需平台当期样本到齐后
才显示周增。旧快照仍可展示榜单和历史趋势，缺少匹配标识时周增显示「暂无数据」。
部署后运行一次 `python build_cv_ranks.py` 可按远端最新播放量补发榜单和趋势，无需重新抓取播放量。

CV 趋势仅发布 v3，field 使用 `<平台>:<cvKey>`，快照带 `cvIdentityVersion: 1`。发布和维护入口不再读取或写入 CV trend v2，也不再执行自动迁移回退。现存远端 v2 数据和本地备份暂时保留，后续删除 v2 不会被榜单发布重新创建。既有 v3 历史及迁移审计标记继续保留；本期重发只替换对应日期样本，其他日期按 50 个采样日期的保留策略合并。

- `rankings.combined` 和 `paidRankings.combined` 按统一 CV 合计猫耳和漫播的播放量，再取前 30 名。明细和播放量按平台及 `dramaId` 分列，付费资格按各条剧目记录判定。`workCount` 只统计该 CV 在各榜实际纳入的唯一作品。双平台作品数、播放量和搭档榜共用 `cvKey` 区分 CV。平台 ID 唯一命中 CVID 映射时使用规范身份，其余按平台及 ID 区分，缺少 ID 时按平台及显示名区分。
- `seriesCountRankings.combined` 先按系列表归并各平台的季度，再匹配两平台的作品。规范化标题、媒介、题材及整组规范主役一致，且两边各有唯一候选时，只计 1 部。同一平台明确标注的原版和重录版，在标题、媒介、题材和整组主役一致且候选唯一时归为一部。作品数榜和搭档榜按同一归并结果计数。作品明细的 `dramaIds` 按平台列出该 CV 实际参与的剧目。对应的 `seriesCountMeta.combined` 记录两平台源库版本。
- `partnerRankings.workCount` 和 `partnerRankings.viewCount` 只统计纯爱、言情。逐条剧目识别同场主役阵容：两位主役自动成对，多主役读取 `drama:partner-overrides:v1`。同一组合在一个系列计 1 部，播放量按该组合实际参与的各平台剧目累加。次数榜只收录合作满 4 部的搭档，并保留第 30 名并列。播放量榜按播放量取前 30 名。
- 搭档配置以 `missevan:dramaId` 或 `manbo:dramaId` 为键，每条包含 `pairs`。其中每对由两个 `{cvName, cvId}` 对象组成，CVID 使用该平台的 ID 字符串。仅有姓名的主役可填 `"cvId": null`，此时 `cvName` 必须在该剧当前主役中唯一匹配。空数组表示确认无搭档。缺少确认或已失效的多主役记录列在 `partnerReview.pending`，其余剧目照常进榜。
- 播放量缺失的记录仍参与作品数统计。搭档明细中缺失的播放量显示为 `null`，源缓存显式为 `null` 的采样沿用现有规则按 0 处理。

每周任务 `run_weekly_cv_update.ps1` 的执行顺序为：

```text
refresh_watch_counts.py --refresh-all
    → latest + history 原子上传并回读 ✅
    → 空 createTime 补全并发布 info v2 ✅
    → build_cv_ranks.py（播放量榜 + 按系列作品总数榜）✅
    → build_weekly_growth_ranks.py --expected-end-date <UTC日期> ✅
    → update_rank_meta.py cv ✅
    → update_rank_meta.py watchcountGrowth ✅

刷新、上传、回读或日期校验失败 ❌ 后续榜单/Meta 步骤跳过
```

当前线上数据只更新 info v2；`missevan:info:v1`、`manbo:info:v1` 属于已退役兼容快照，维护脚本不会同时写入。

周更的播放量入口独立于猫耳信息刷新，不抓取或合并主役 CV，也不执行 CV 搜索和头像补抓。
它复用平台详情更新付费、会员、非空封面和非空 `soundIds`；`--refresh-all` 还会尝试补齐空
`createTime`。猫耳优先使用当前详情中的分集时间，必要时每剧追加一次声音详情请求，仅读取
日期；漫播复用当前详情，不追加日期请求。共享的剧集 ID 校验不增加请求：猫耳主详情归属
缺失或不符会中止本轮；补日期的声音响应归属不符则保持日期为空，不影响已校验的播放量。
后续 CV 榜和增量榜仅读取现有 CV 与播放量数据，不请求平台演员接口。

## 4. 清理漫播收费规则

脚本：`clean_manbo_pricing.py`

用途：

- 实时请求漫播 `dramaDetail?dramaId=...`
- 清理 `manbo-drama-info.json` 中命中的免费剧和 `100红豆剧`
- 同步删除 `manbo-watch-counts.json` 中对应 `dramaId`
- 不更新 `missevan&manbo-cvid-map.json`
- 不更新 SQLite

当前删除规则：

- 免费剧：
  `data.price=0`、`data.memberPrice=0`，
  且所有 `setRespList[].price=0`、`setRespList[].memberPrice=0`、`setRespList[].vipFree=0`
- `100红豆剧`：
  `data.price=100`、`data.memberPrice=100`，
  且所有 `setRespList[].price=0`、`setRespList[].memberPrice=0`、`setRespList[].vipFree=0`

用法：

```powershell
python clean_manbo_pricing.py
```

说明：

- 脚本会直接改写 `manbo-drama-info.json` 和 `manbo-watch-counts.json`
- 会在控制台输出本次删掉的 `dramaId + 标题 + 分类`
- 如果某些 `dramaId` 在脚本例外名单中，会被强制保留
- 跑完之后如果要同步最终库，需要手动执行：

```powershell
python rebuild_sqlite_from_libraries.py
```

## 5. 重建 SQLite

脚本：`rebuild_sqlite_from_libraries.py`

用途：

- 根据两个 `drama-info`、两个 `watch-count` 和 `missevan&manbo-cvid-map.json` 重建 `DramasByCV.sqlite`
- 可选同时导出 Excel

用法：

```powershell
python rebuild_sqlite_from_libraries.py
python rebuild_sqlite_from_libraries.py --export-workbook
```

聚合规则：

- 同平台 + 同 catalog + 同基础系列名 的多季合并为一行
- 跨平台或跨 catalog 不合并
- `role_names` 会 trim、去掉汉字之间空格、去重，并使用 `/` 连接
- `create_month` 取同系列最早的非空值
- `total_play_count` 为同系列全部 `dramaId` 播放量之和

## 6. 导出 Excel

脚本：`export_sqlite_to_workbook.py`

用途：

- 根据当前 `DramasByCV.sqlite` 导出 `DramasByCV_merged.xlsx`

用法：

```powershell
python export_sqlite_to_workbook.py
```

## 7. 抓取榜单与弹幕数据

脚本：`fetch_rank_data.py`

用途：

- 抓取双平台榜单并写入 `ranks.json`
- 合并 Upstash ongoing ID，补齐脱榜但仍需关注的剧目
- 按 12 小时缓存窗口决定是否刷新剧目 detail
- 刷新弹幕 UID 统计，并上传 partial / history / full rank store 到 Upstash

普通模式：

- 会先加载当前 store（优先远端 partial + 最新 metrics，失败再回退本地 `ranks.json`）
- 拉取榜单后，把榜单 ID 和 ongoing ID 合并去重
- 如果某个 drama 的 `fetched_at` 仍在 12 小时内，则默认跳过 detail 刷新
- 传 `--force` 时忽略 12 小时缓存，直接刷新选中的剧目
- 双平台同时开启时，猫耳和漫播的榜单抓取并行，detail 刷新也并行
- 传 `--resume-418-hours 3` 时，猫耳 detail 抓取命中终止性 `418` 会把双平台未完成 ID 原子保存到 `logs/rank-fetch-418-checkpoint.json`；三小时内重跑只处理 pending ID，成功发布后删除 checkpoint，过期后自动全量刷新

弹幕规则：

- 默认会随 detail 一起刷新弹幕 UID 统计
- 传 `--skip-danmaku` 时，本次被更新到的 drama 会显式把 `danmaku_uid_count` 写成 `null`
- 除猫耳人气/畅销榜第 31–50 位外，不在弹幕目标子集里的 drama 会继续刷新 detail，并保留已有 `danmaku_uid_count`
- 猫耳人气周榜、人气月榜、畅销周榜、畅销月榜保存前 50 位；仅前 30 位计算弹幕 UID
- 仅位于上述榜单第 31–50 位、未进入任一榜前 30 且不在 ongoing 的 drama，会把 `danmaku_uid_count` 写成字符串 `"无需抓取"`
- `danmaku_uid_count` 的公开类型为非负整数或 `"无需抓取"`；补填和 `--only-danmaku` 均跳过该字符串
- 当天没有榜单记录且当天采集到的指标全为空时，trend 不会为历史剧创建当天样本，已有历史样本会保留；有效的 `0`、已采指标或榜单记录仍会写入

`--only-danmaku`：

- 不拉榜单，也不重新读取 ongoing
- 直接遍历当前 store 里已有的 drama metrics
- 传 `--force` 时，直接刷新这些现有 drama 的弹幕
- 不传 `--force` 时，只有在 `danmaku_uid_count` 为正且 `fetched_at` 仍在 12 小时缓存内时才跳过；其他情况都会刷新

空弹幕修复：

- `--repair-null-danmaku` 默认只修复 latest 或当天 trend 中为空、且仍属于当前弹幕采集范围的剧目；范围按 `ranks:latest` 已保存榜单和 ongoing 记录计算，不会重新抓榜
- 猫耳按标准榜各自的弹幕限额（前 30 位）并入 ongoing；漫播按非巅峰榜并入 ongoing。两平台都会排除归档剧，猫耳也排除标记为 `无需抓取` 的剧目；漫播仅巅峰榜剧目继续排除，除非它也在 ongoing
- 手动维护整份 latest / trend 缓存时，显式使用 `--repair-null-danmaku --repair-all-null-danmaku`。这个选项仍保留归档、`无需抓取` 和漫播巅峰榜过滤
- `--dry-run` 只列出目标，不抓取、不发布；必要远端数据读取失败仍会报错
- 正常修复只要仍有目标失败，命令就以非零状态退出；已成功的剧目仍会发布，部分失败时会保留 418 checkpoint

```powershell
python fetch_rank_data.py --repair-null-danmaku --dry-run
python fetch_rank_data.py --repair-null-danmaku
python fetch_rank_data.py --repair-null-danmaku --repair-all-null-danmaku --dry-run
```

常用命令：

```powershell
python fetch_rank_data.py
python fetch_rank_data.py --skip-danmaku
python fetch_rank_data.py --force
python fetch_rank_data.py --force --resume-418-hours 3
python fetch_rank_data.py --only-danmaku
python fetch_rank_data.py --only-danmaku --force
python fetch_rank_data.py --missevan-only
python fetch_rank_data.py --manbo-only
```

## 8. 生成图片

榜单图：

```powershell
python render_rank_images.py
```

明细图：

```powershell
python render_rank_detail_images.py
```

这两个脚本都依赖当前的 `DramasByCV.sqlite`。

执行时会在控制台依次要求输入两个日期：

- 猫耳数据截至日期
- 漫播数据截至日期

输入后，图片页脚会自动使用下面这种格式：

```text
猫耳数据截至date，漫播数据截至date
```

例如：

```text
请输入猫耳数据截至日期（如 2026/4/7）：2026/4/6
请输入漫播数据截至日期（如 2026/4/7）：2026/4/7
```

如果两张图想使用同一组日期，需要分别在各自脚本执行时各输入一次。

## 推荐顺序

如果你要完整更新一次数据，建议顺序是：

```powershell
python append_missevan_ids.py <ids>
python append_manbo_ids.py <ids>
python clean_manbo_pricing.py
python refresh_watch_counts.py
python rebuild_sqlite_from_libraries.py --export-workbook
python render_rank_images.py
python render_rank_detail_images.py
```

如果你只是在补源库，不想动 SQLite，就停在前两步或前三步。

## 注意事项

- `missevan&manbo-cvid-map.json` 当前允许存在重复或歧义记录
- 所有脚本都按“保守更新”处理，不会自动帮你合并疑似重复 CV
- 如果输出里出现 `ambiguous`，建议先手动检查 map 再继续后续步骤
