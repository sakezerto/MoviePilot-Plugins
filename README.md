# MoviePilot 本地插件（V3）

懒人自用插件集，均为运行时猴子补丁，不修改 MoviePilot 核心文件，停用即恢复原生逻辑。

| 插件 ID | 名称 | 版本 | 索引 | 用途 |
|---|---|---|---|---|
| `CureTMDbAnime` | CTMDbA | 3.2.5 | `package.v3.json` | 番剧多季拆分（基于 `wikrin/moviepilot-plugins` 3.1.2 定制，支持自动沿用 Emby 剧集组与 PT 乱序集号识别） |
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

# CTMDbA · CureTMDbAnime（定制版 v3.2.5）

基于上游 [`wikrin/moviepilot-plugins`](https://github.com/wikrin/moviepilot-plugins) 的 V3 插件 `CureTMDbAnime` `3.1.2` 定制，配合 [`sakezerto/CureTMDbAnime`](https://github.com/sakezerto/CureTMDbAnime)（`ghcr.io/sakezerto/curetmdbanime:latest`）的剧集组跳过与 Emby 联动功能使用。

## 相对上游 3.1.2 的改动

1. **自动沿用 Emby 剧集组（只在 Emby 设一次，MP 无需重复配置）**：
   - 后端将 Emby 同步到的剧集组 ID 通过响应头 `X-CureTMDb-Episode-Group` 下发给插件。
   - MoviePilot 执行识别 / 手动整理 / 自动整理 / 搜索 / 订阅匹配时，若用户未在 MP 手动指定剧集组，插件自动注入 Emby 剧集组（包括订阅匹配中被核心 `.clear()` 清空季集的缓存 `MediaInfo` 也会自动恢复剧集组季集），随后紧接执行 CTMDbA 全套 PT 集号识别修正。
   - 若你在 MP 中手动另选了剧集组，仍优先以 MP 手选为准；在 Emby 清空剧集组后自动恢复 CureTMDb 分季。
2. **剧集组场景下保留全套 CTMDbA 识别引擎（应对 PT 站各种分季乱象）**：
   - 后端跳过 CureTMDb 虚拟分季（保证 Emby 剧集组刮削不被干扰），同时在拦截 `/3/tv/episode_group/{id}` 时自动提取并持久化**安全剧集组逐集映射**（仅映射与剧集组有效季集点不冲突的原 TMDB 集点，不误伤已按剧集组正确命名的资源）。
   - 插件通过 `/cache/mapping/{tmdb_id}?episode_group={group_id}` 拉取剧集组安全映射并运行全套 5 策略决策引擎：
     - 压根不分季、纯粹集数连续（如 `S01E13` / `E13`）→ 显式映射 / 累计集数定位
     - 集数连续但也分季度（如 `S02E13`、`S03E25`）→ 累计集数定位（含缺失季连续集号增强）
     - 集数不连续、分季度与目标不同（如 `S02E05`、`S03E05` 或无季号）→ 制作周期定位 / 播出窗口推断
3. **修复上游 CTMDbA 在剧集组、混合命名、订阅匹配与多集整理下的缺陷**：
   - `patch.py`：识别钩子改为补丁 `TheMovieDbModule._build_media_info_result` 与 `_async_build_media_info_result`（在剧集组季集填充**之后**触发）；整理钩子透传 `task.manual`，避免手动整理被旧下载历史强行覆写。
   - `engine.py`：兼容 MoviePilot 剧集组 `season_info`（`order` 与内联 `episodes[].air_date`）；保护整季合集不被 `normalize_episode_range` 误截为单集（如 `12+13` 下的 `S02E01-E13`、`S02E13-E25`）；支持终点越界连续合集（`S02E13-E25` → `S02E01-E13`）与带发种时间的边界碰撞消歧（`S02E13` → `S02E01`）；不再对标题明写 `S01` / `第一季` 的补档单集按播出窗口改季；防御首日多集连播且 TMDB 未录全时反向跳回更早季；修复 `production_cycle` 将缺失的高季号（如 `S03`）错误映射到第 1 制作周期（`S01`）的缺陷。
4. **短缓存与多集下载历史保护**：
   - 将 `_load_mapping` 缓存 TTL 由 2 小时缩短为 **30 秒**并纳入 `episode_group` 作为缓存键；整理阶段仅在单集种子或集数长度一致的合并单文件时整体沿用下载历史，彻底避免首日连播/合集种子（如 `E01-E02`、`E01-E04`）把包内每个单集文件覆写成同一范围互相覆盖，并过滤切换剧集组前遗留的越界旧记录。
5. **保留原作者仓库直接升级/换源**：
   - 保持插件 ID 为 `CureTMDbAnime`、版本号提升至 `3.2.5`（高于上游 `3.1.2`），与现有配置、历史记录及前端联邦资源完全兼容。
   - **GitHub 源**：保留 `wikrin/moviepilot-plugins` 同时添加本仓库；若已安装旧版且已绑定原仓库，在 MoviePilot V3 插件卡片的「切换来源 / 换源」中选择 `sakezerto/MoviePilot-Plugins`（`3.2.5`）即可无损升级，现有配置自动保留。
   - **本地仓库（`PLUGIN_LOCAL_REPO_PATHS`）**：因本地版本 `3.2.5 > 3.1.2`，MoviePilot V3 会直接优先选用本仓库的 `3.2.5` 版本。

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
