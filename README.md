# MoviePilot 本地插件（V3）

懒人自用插件集，均为运行时猴子补丁，不修改 MoviePilot 核心文件，停用即恢复原生逻辑。

| 插件 ID | 名称 | 版本 | 索引 | 用途 |
|---|---|---|---|---|
| `CureTMDbAnime` | CTMDbA | 3.2.4 | `package.v3.json` | 番剧多季拆分（基于 `wikrin/moviepilot-plugins` 3.1.2 定制，支持自动沿用 Emby 剧集组与 PT 乱序集号识别） |
| `EpisodeSelectFallback` | 选集容错 | 1.0.0 | `package.v2.json` | 修正站点季划分与 TMDB 不一致时的选集失败与永久暂停 |
| `U115ChunkSizer` | 115上传分片调节 | 1.0.3 | `package.v2.json` | 按目标分片数和自定义 MiB 档位调整 115 首选上传分片大小 |

MoviePilot V3 会同时扫描仓库内的 `package.v3.json` 与 `package.v2.json`（兼容 `v3: true`），因此原生 V3 插件（`plugins.v3/`）与 V2/V3 通用插件（`plugins.v2/`）可在同一仓库共存。

## 安装到本地仓库

适用于支持 `PLUGIN_LOCAL_REPO_PATHS` 的 MoviePilot。

1. 将整个仓库目录存入宿主机持久化目录。
2. 将它映射到容器中的独立目录，例如 `/local-plugins/mp`。这里是插件源仓库，不能覆盖 `/app/app/plugins` 整个目录。
3. 设置 `PLUGIN_LOCAL_REPO_PATHS=/local-plugins/mp`。若已有路径，用逗号追加，保留原值。
4. 重建或重启容器让环境变量生效，打开插件市场安装所需插件并启用。

```yaml
environment:
  PLUGIN_LOCAL_REPO_PATHS: /local-plugins/mp
volumes:
  - /你的持久化目录/MoviePilot-Plugins:/local-plugins/mp:ro
```

也可以直接把本仓库地址 `https://github.com/sakezerto/MoviePilot-Plugins` 添加到插件市场作为 GitHub 源。

---

# 选集容错 · EpisodeSelectFallback

修正 MoviePilot 下载器「选集只按文件名原始集号硬比目标集数」导致的下载失败。

## 问题

`episodes` 非空时 MoviePilot 先以暂停状态添加任务，再调下载器的 `_select_download_files` 选集：把文件名解析出的集号与目标集数取子集，季号从不参与匹配，失败就报「未找到目标集数」并把任务**永久留在暂停**。qBittorrent 的「强制启动」开关也绕不过这一步。

站点季划分与 TMDB 不一致时（站点把第二季写进 S01 连续编号）会出两类问题：

- 单集种子：订阅要 `S02E08`，站点种子是 `S01E20`，直接报错并卡暂停。
- 整包种子：包里存在 `S01E08`，原生逻辑会命中这个**数字相同、季不同**的错集，静默下错。

同类问题上游记录：<https://github.com/jxxghp/MoviePilot/issues/7417>。V3.2.6 的 PR #7345 只修了「单集种子内仅一个视频文件」的降级场景，多文件整包仍按原始集号硬匹配。

## 行为

接管 `QbittorrentModule._select_download_files` 与 `TransmissionModule._select_download_files`，按以下顺序选文件：

1. **集号偏移**：命中关键词规则时，先把文件集号减去偏移再与目标集比较。偏移 = 文件集号 − 目标集号，例如 `S01E20` 对 `S02E08` 就是 `12`。已知偏移优先于严格匹配，否则整包里那个同号错集会被先命中。
2. **严格匹配**：与原生一致，视频集号与目标集有交集即覆盖，多集文件允许连带下载。
3. **唯一视频兜底**：只请求一集、且种子内只有一个单集或无集号视频时直接选中它（这是上游对单集种子的修法）。
4. **顺序对位**：目标集升序与单集视频升序一一配对，需手动开启。
5. **失败降级**：全部未命中时默认 `resume_all`（下载整包并启动），可选 `keep_paused` 保持原生报错行为与文案。

选集命中后会登记 hash 与实际选中的文件名，并包装 `DownloadHistoryOwner._settle_download_success`，把 `file_list` 收敛到真正选中的文件、`episodes` 置空，避免下载历史用同一套原始集号把 `S01E20` 又过滤掉一次，导致历史里没有文件明细、后续整理认不到。

附属文件规则：无集号的非视频文件（字体包、NFO）由 `keep_aux` 决定是否保留；带集号的字幕/音轨（`Show.S01E20.chs.ass`）始终跟着**同集**视频下载，不会因为集号不在目标集里被排除，也不会拖入其它集的字幕。

### 自动学习偏移

开启 `learn_offset` 后，若走「唯一视频兜底」且文件集号与目标集号不等，把差值按作品名记为关键词偏移，下次同作品直接命中「集号偏移」策略。已学习条目在插件详情页可见，最多保留 100 条，手填规则优先。

## 配置

| 项 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 启用选集容错 |
| `downloader` | `["qbittorrent","transmission"]` | 生效的下载器 |
| `offset_rules` | 空 | 每行 `关键词 = 偏移`，关键词用 `\|` 分隔，任一命中即生效 |
| `keep_aux` | `true` | 保留无集号的非视频附属文件（字幕、字体包等） |
| `learn_offset` | `true` | 自动学习集号偏移 |
| `sequential` | `false` | 启用顺序对位兜底 |
| `on_failure` | `resume_all` | 全部策略失败时下载整包 / 保持原生暂停 |

示例：`野生的大魔王 = 12`（`S01E20` ↔ `S02E08`）。反向情况填负数，例如站点少算一季填 `-12`。

## 已知边界

- 这是运行时猴子补丁，依托宿主内部方法而非稳定 SDK。插件启动时校验目标必须是静态方法且参数名为 `server, torrent_hash, episodes, custom_words`，不符时只报错不替换。若 V3 后续改签名，需要跟随适配。
- 偏移规则只按关键词字符串匹配种子名，作品别名、罗马数字差异需要自己补规则。
- 「顺序对位」在集号完全缺失或包内视频数与目标集数不等时会退化为失败降级，不猜。
- 只影响启用之后新提交的下载；已在暂停状态的老任务需要手动重新提交或删除。
- 下载历史包装按 `download_hash` 一次性消费登记，同一 hash 重复结算时第二次回到原生逻辑。
- 插件守护服务每 10 分钟检查补丁是否丢失（模块热重载会丢），丢失则重装。

## 停用与卸载

停用、卸载或插件服务停止时恢复原始静态方法与原始历史结算方法；只还原自己安装的替换体，若已被其他代码替换则不覆盖。不建议同时启用操作同一方法的插件。直接删除源码不会触发生命周期，请先停用/卸载，必要时重启 MoviePilot。

## 验证

本插件只在模块替身环境中验证，**未在真实 MoviePilot 容器 + 真实 qBittorrent / Transmission 上联调**。覆盖场景：

| 场景 | 期望 |
|---|---|
| `S01E20` 单集种子，目标 `E08` | 原生失败；插件选集成功并启动 |
| 整包 `S01E01..E24`，目标 `E08`，规则偏移 12 | 选 `E20`，排除同号错集 `E08` |
| 无规则、目标集不在包内 | 默认整包下载并启动；`keep_paused` 下文案与原生一致 |
| 唯一视频 `S01E20`，目标 `E08` | 兜底成功并学习偏移 12 |
| 带集号字幕 `S01E20.chs.ass` / `S01E20.eng.srt` | 跟同集视频一起下载，`S01E21` 字幕被排除 |
| 12 文件包 `S01E13..E24`，目标 `E08`，规则偏移 12 | 只选中 `S01E20`（第 8 个文件） |
| Transmission 分支 | 先确认暂停 → 设文件 → 启动 |
| 下载历史 | `feeds S01E20` 不再被原始集号过滤为空 |
| 停用后 | 完全回到原生失败行为 |
| 正常编号资源 | 行为与原生一致，不多选也不少选 |

语法检查：`python -m py_compile plugins.v2/episodeselectfallback/__init__.py`。

## 源码依据

核对版本 V3.2.5（实测版本）与 V3.2.6：

- 选集实现：`app/modules/qbittorrent/__init__.py` `_select_download_files` / `_finish_selected_download`
- Transmission 对照：`app/modules/transmission/__init__.py`
- 下载历史：`app/chain/download/history.py` `DownloadHistoryOwner._settle_download_success`
- 提交链路：`app/chain/download/submission.py`
- 插件基类 SDK：`app/sdk/plugin/base.py`
- 旧导入兼容映射：`app/runtime/compat/manifest.py`

---

# 115上传分片调节 · U115ChunkSizer

本地插件，无额外 Python 依赖，不修改 MoviePilot 核心文件。插件 ID：`U115ChunkSizer`。

补丁目标在 V3.2.3 未变：`app/modules/filemanager/storages/u115.py` 中 `@staticmethod __get_upload_part_size(file_size)`，调用点仍为 `preferred_size=self.__get_upload_part_size(file_size)`。插件启动时校验目标必须仍是静态方法且只有一个名为 `file_size` 的位置参数，不符时只报错、不替换。

代价：`U115Pan` 属于宿主内部模块而非稳定 SDK，V3 后续版本若再次改名或改签名，需要跟随适配。

## 配置及行为

默认启用：`enabled=true`，`steps_mb="100,256,512,1024"`，`target_parts=96`。
档位单位为 MiB，仅保留正整数，插件不设档位上限，支持中文逗号，自动排序去重；全部非法时回退默认档位。目标分片数非正整数时回退到 96。
默认移除 10/16/32/64 MiB 档位，确保中小文件从 100 MiB 起步。单片变大可减少分片数量，但失败时重传成本也会上升。

计算时使用整数向上取整，选取不小于 `文件字节数 / 目标分片数` 的最小档位；目标超过最大档位时取最大档位，零、负数或异常文件大小返回最小档位，与核心方法的边界处理一致。

| 文件/配置 | 首选分片大小 |
|---|---:|
| 1 GiB，默认配置 | 100 MiB |
| 1 GiB，添加 64 档位 | 64 MiB |
| 1 GiB，默认档位，目标改为 15 | 100 MiB |
| 10 GiB，默认配置 | 256 MiB |

这是运行时猴子补丁。只影响本进程内后续调用该方法的上传；已经计算好分片大小的上传不变。核心会将返回值交给 `oss2.determine_part_size`，SDK 可能进一步调整，目标分片数不是硬性上限。

停用、正常卸载或插件服务停止时恢复原始静态方法。重复初始化和模块热重载不会把本插件旧补丁当作原始方法。如果其他代码随后替换了同一方法，停止时不会覆盖它。

## 验证

测试代码单独提供在交付目录 `tests/test_u115chunksizer.py`，GitHub 发布压缩包不包含测试。运行 `python -B -m unittest discover -s tests -v`。
语法检查：`python -m py_compile plugins.v2/u115chunksizer/__init__.py`。

核对依据（2026-11-01；V2 见 `v2` 分支，V3 见 `v3.2.3` 标签，两者都可能继续变更）：

- V2：[115 存储实现](https://github.com/jxxghp/MoviePilot/blob/v2/app/modules/filemanager/storages/u115.py)、[插件基类](https://github.com/jxxghp/MoviePilot/blob/v2/app/plugins/__init__.py)、[本地仓库加载](https://github.com/jxxghp/MoviePilot/blob/v2/app/helper/plugin.py)、[插件生命周期](https://github.com/jxxghp/MoviePilot/blob/v2/app/core/plugin.py)
- V3：[115 存储实现](https://github.com/jxxghp/MoviePilot/blob/v3.2.3/app/modules/filemanager/storages/u115.py)、[插件基类 SDK](https://github.com/jxxghp/MoviePilot/blob/v3.2.3/app/sdk/plugin/base.py)、[旧导入兼容映射](https://github.com/jxxghp/MoviePilot/blob/v3.2.3/app/runtime/compat/manifest.py)、[索引代际与兼容判定](https://github.com/jxxghp/MoviePilot/blob/v3.2.3/app/adapters/external/plugin/client.py)、[系统版本校验](https://github.com/jxxghp/MoviePilot/blob/v3.2.3/app/domain/plugin.py)

## 升级与卸载

升级前保存现有配置并停用插件；更新持久化源仓库中的本插件源码及索引条目，然后在 MoviePilot 中重新安装/重载插件并核对配置。GitHub 源安装时发布新版本并同步提高源码及索引版本号，再通过插件市场升级。卸载使用 MoviePilot 插件界面，先停用可立即恢复原始逻辑。

## 版本记录

- 1.0.3：索引 `system_version` 放宽至 `>=2.0.0,<4`，`v3` 置 `true`，源码只更新版本号与说明。
- 1.0.2：取消分片档位 1024 MiB 上限，支持任意正整数档位，补充服务端限制提示。
- 1.0.1：配置页主题色卡片、响应式双列输入与折叠提示；状态页区分已生效、未启用与兼容性错误。
- 1.0.0：首个版本。

---

# CTMDbA · CureTMDbAnime（定制版 v3.2.2）

基于上游 [`wikrin/moviepilot-plugins`](https://github.com/wikrin/moviepilot-plugins) 的 V3 插件 `CureTMDbAnime` `3.1.2` 定制，配合 [`sakezerto/CureTMDbAnime`](https://github.com/sakezerto/CureTMDbAnime)（`ghcr.io/sakezerto/curetmdbanime:latest`）的剧集组跳过与 Emby 联动功能使用。

## 相对上游 3.1.2 的改动

1. **自动沿用 Emby 剧集组（只在 Emby 设一次，MP 无需重复配置）**：
   - 后端将 Emby 同步到的剧集组 ID 通过响应头 `X-CureTMDb-Episode-Group` 下发给插件。
   - MoviePilot 执行识别 / 手动整理 / 自动整理 / 搜索时，若用户未在 MP 手动指定剧集组，插件自动调用 MP 原生 `get_tv_group_seasons` + `_fill_group_season_info` 注入 Emby 的剧集组，随后紧接执行 CTMDbA 全套 PT 集号识别修正，直接按 Emby 的剧集组重命名入库。
   - 若你在 MP 中手动另选了剧集组，仍优先以 MP 手选为准；在 Emby 清空剧集组后自动恢复 CureTMDb 分季。
2. **剧集组场景下保留全套 CTMDbA 识别引擎（应对 PT 站各种分季乱象）**：
   - 后端跳过 CureTMDb 虚拟分季（保证 Emby 剧集组刮削不被干扰），同时在拦截 `/3/tv/episode_group/{id}` 时自动提取并持久化**安全剧集组逐集映射**（仅映射与剧集组有效季集点不冲突的原 TMDB 集点，不误伤已按剧集组正确命名的资源）。
   - 插件通过 `/cache/mapping/{tmdb_id}?episode_group={group_id}` 拉取剧集组安全映射并运行全套 5 策略决策引擎：
     - 压根不分季、纯粹集数连续（如 `S01E13` / `E13`）→ 显式映射 / 累计集数定位
     - 集数连续但也分季度（如 `S02E13`、`S03E25`）→ 累计集数定位（含缺失季连续集号增强）
     - 集数不连续、分季度与目标不同（如 `S02E05`、`S03E05` 或无季号）→ 制作周期定位 / 播出窗口推断
3. **修复上游 CTMDbA 在剧集组、混合命名与多集整理下的缺陷**：
   - `patch.py`：识别钩子改为补丁 `TheMovieDbModule._build_media_info_result` 与 `_async_build_media_info_result`（在剧集组季集填充**之后**触发）；整理钩子透传 `task.manual`，避免手动整理被旧下载历史强行覆写。
   - `engine.py`：兼容 MoviePilot 剧集组 `season_info`（`order` 与内联 `episodes[].air_date`）；保护整季合集不被 `normalize_episode_range` 误截为单集（如 `12+13` 下的 `S02E01-E13`、`S02E13-E25`）；支持终点越界连续合集（`S02E13-E25` → `S02E01-E13`）与带发种时间的边界碰撞消歧（`S02E13` → `S02E01`）；不再对标题明写 `S01` / `第一季` 的补档单集按播出窗口改季；防御首日多集连播且 TMDB 未录全时反向跳回更早季。
4. **短缓存与多集下载历史保护**：
   - 将 `_load_mapping` 缓存 TTL 由 2 小时缩短为 **30 秒**并纳入 `episode_group` 作为缓存键；整理阶段仅在单集种子或集数长度一致的合并单文件时整体沿用下载历史，彻底避免首日连播/合集种子（如 `E01-E02`、`E01-E04`）把包内每个单集文件覆写成同一范围互相覆盖，并过滤切换剧集组前遗留的越界旧记录。
5. **保留原作者仓库直接升级/换源**：
   - 保持插件 ID 为 `CureTMDbAnime`、版本号提升至 `3.2.4`（高于上游 `3.1.2`），与现有配置、历史记录及前端联邦资源完全兼容。
   - **GitHub 源**：保留 `wikrin/moviepilot-plugins` 同时添加本仓库；若已安装旧版且已绑定原仓库，在 MoviePilot V3 插件卡片的「切换来源 / 换源」中选择 `sakezerto/MoviePilot-Plugins`（`3.2.4`）即可无损升级，现有配置自动保留。
   - **本地仓库（`PLUGIN_LOCAL_REPO_PATHS`）**：因本地版本 `3.2.4 > 3.1.2`，MoviePilot V3 会直接优先选用本仓库的 `3.2.4` 版本。

---

# 目录结构

```text
MoviePilot-Plugins/
├── icons/
│   └── ctmdbanime.png
├── package.v2.json
├── package.v3.json
├── README.md
├── plugins.v2/
│   ├── episodeselectfallback/
│   │   └── __init__.py
│   └── u115chunksizer/
│       └── __init__.py
└── plugins.v3/
    └── curetmdbanime/
        ├── __init__.py
        ├── correction.py
        ├── runtime.py
        ├── ...
        └── dist/assets/
```
