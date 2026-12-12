"""
元数据修正编排；核心分季决策继续由 engine 承担。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable

from app.db.models.downloadhistory import DownloadHistory
from app.sdk.cache import cached
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.media import MediaInfo, MetaBase

from .config import CureTMDbAnimeConfig
from .engine import MetaCorrectionUseCase
from .history import HistoryStore
from .patch import MonkeyPatchManager
from .runtime import ServiceController, ServiceError, redact


class CorrectionService:
    """
    隔离修正异常并记录通过目标准入的动画资源。
    """

    def __init__(
        self,
        *,
        runtime: ServiceController,
        patch_manager: MonkeyPatchManager,
        chain,
        config_provider: Callable[[], CureTMDbAnimeConfig],
        history_provider: Callable[[], HistoryStore | None],
    ):
        """
        注入运行时、补丁和历史提供者，不在构造时访问外部服务。
        """
        self.runtime = runtime
        self.patch_manager = patch_manager
        self.chain = chain
        self._config_provider = config_provider
        self._history_provider = history_provider
        self.use_case = MetaCorrectionUseCase()

    @property
    def config(self) -> CureTMDbAnimeConfig:
        """
        获取当前配置，重载后不保留旧配置副本。
        """
        return self._config_provider()

    @property
    def history(self) -> HistoryStore | None:
        """
        获取当前历史记录对象；生产钩子会为单次修正单独捕获对象，以隔离插件重载。
        """
        return self._history_provider()

    def configure(self, config: CureTMDbAnimeConfig):
        """
        根据已验证配置替换纯修正策略。
        """
        self.use_case = MetaCorrectionUseCase(
            grace_episodes=config.grace_episodes,
            assume_season_by_window=config.assume_season_by_window,
            production_cycle_gap_days=config.production_cycle_gap_days,
        )

    # 采用独立缓存区名（键中包含 episode_group）和 30 秒短 TTL：
    # 既可吸收搜索/订阅批量刷新的突发请求，又能在 Emby/MP 切换剧集组后快速同步。
    @cached(region=f"{__package__}:CureTMDbAnime:_load_mapping_v4", ttl=30)
    def _load_mapping(
        self,
        address: str,
        tmdb_id: int,
        generation: int,
        episode_group: str = "",
    ) -> tuple[dict, bool, str]:
        """
        按服务地址、媒体、服务启动编号和剧集组短时缓存季集映射、跳过状态与后端同步的剧集组 ID。
        """
        # 地址、服务启动编号和剧集组进入缓存键，避免切换模式、重启或切换剧集组后复用旧映射。
        result, bypassed, synced_group = self.runtime.request_mapping(
            tmdb_id,
            timeout=2,
            address=address,
            episode_group=episode_group or None,
        )
        mapping = {}
        for season, episodes in result.items():
            if not isinstance(episodes, dict):
                continue
            for episode, item in episodes.items():
                try:
                    mapping[(int(season), int(episode))] = (
                        int(item["season"]),
                        int(item["episode"]),
                    )
                except (TypeError, ValueError, KeyError):
                    continue
        return mapping, bypassed, synced_group

    def resolve_synced_episode_group(self, tmdb_id: int) -> str:
        """
        查询 CureTMDbAnime 后端是否已同步该剧的 Emby 剧集组 ID（复用 30 秒缓存，异常时静默返回空）。
        """
        if not tmdb_id or not self.runtime.config:
            return ""
        try:
            _, _, synced_group = self._load_mapping(
                self.runtime.base_url,
                int(tmdb_id),
                self.runtime.generation,
                "",
            )
            return synced_group
        except Exception as error:  # noqa: BLE001 -- 自动同步剧集组失败不得中断识别
            logger.debug(
                f"查询 Emby 同步剧集组失败，沿用默认识别: tmdb_id={tmdb_id}, err={redact(str(error))}"
            )
            return ""

    @staticmethod
    def _apply_episode_group_seasons(mediainfo: MediaInfo, episode_group: str) -> bool:
        """
        在重建被 clear() 的 MediaInfo 时，同步恢复剧集组季集结构，
        避免回退为原生 TMDB 单季结构导致 subscription 阶段误触发 production_cycle 改写。
        """
        if not episode_group:
            return False
        try:
            from app.chain.tmdb import TmdbChain

            group_seasons = TmdbChain().tmdb_group_seasons(episode_group) or []
        except Exception as error:  # noqa: BLE001 -- 拉取剧集组季集失败不得中断修正
            logger.debug(f"恢复剧集组季集失败: episode_group={episode_group}, err={redact(str(error))}")
            return False

        seasons: dict[int, list[int]] = {}
        season_info: list[dict] = []
        for item in group_seasons:
            if isinstance(item, dict):
                season_num = item.get("season_number") or item.get("order")
                ep_count = item.get("episode_count")
                inline_eps = item.get("episodes") if isinstance(item.get("episodes"), list) else None
                if ep_count is None and inline_eps is not None:
                    ep_count = len(inline_eps)
                air_date = item.get("air_date")
                name = item.get("name")
            else:
                season_num = getattr(item, "season_number", None)
                ep_count = getattr(item, "episode_count", None)
                inline_eps = None
                air_date = getattr(item, "air_date", None)
                name = getattr(item, "name", None)
            if not isinstance(season_num, int) or season_num < 1 or not isinstance(ep_count, int) or ep_count < 1:
                continue
            seasons[season_num] = list(range(1, ep_count + 1))
            info_entry = {
                "season_number": season_num,
                "name": name,
                "episode_count": ep_count,
                "air_date": air_date,
            }
            if inline_eps:
                info_entry["episodes"] = inline_eps
            season_info.append(info_entry)

        if not seasons:
            return False
        mediainfo.seasons = seasons
        mediainfo.number_of_seasons = len(seasons)
        mediainfo.season_info = season_info
        mediainfo.episode_group = episode_group
        return True

    @staticmethod
    def _parse_history_numbers(raw: str | None) -> tuple[list[int], bool]:
        """
        将下载历史中的季/集字符串（如 E01、E01-E02、E01-E04、E01,E03、S05）展开为有序正整数列表，
        并标记该列表是否构成单个连续区间。
        """
        text = str(raw or "").strip()
        if not text:
            return [], False
        numbers: set[int] = set()
        for segment in re.split(r"[,，、;；]+", text):
            segment = segment.strip()
            if not segment:
                continue
            range_match = re.fullmatch(r"[SEse]*0*(\d+)\s*[-~～]\s*[SEse]*0*(\d+)", segment)
            if range_match:
                start, end = int(range_match.group(1)), int(range_match.group(2))
                if 1 <= start <= end and end - start <= 2000:
                    numbers.update(range(start, end + 1))
                continue
            for token in re.findall(r"\d+", segment):
                val = int(token)
                if val >= 1:
                    numbers.add(val)
        ordered = sorted(numbers)
        if not ordered:
            return [], False
        is_contiguous = ordered == list(range(ordered[0], ordered[-1] + 1))
        return ordered, is_contiguous

    @staticmethod
    def _download_history_fits_mediainfo(
        seasons: list[int],
        episodes: list[int],
        mediainfo: MediaInfo,
    ) -> bool:
        """
        校验下载历史中的季集是否落在当前目标媒体季集结构内，
        避免切换剧集组或跳过 CureTMDb 后被旧下载历史强行覆写为越界季集。
        """
        if not seasons or not episodes or not mediainfo.seasons:
            return True
        for season in seasons:
            valid_episodes = mediainfo.seasons.get(season)
            if not valid_episodes:
                return False
            valid_set = set(valid_episodes)
            if any(episode not in valid_set for episode in episodes):
                return False
        return True

    def _record(
        self,
        *,
        meta: MetaBase,
        mediainfo: MediaInfo,
        history: HistoryStore,
        before: str,
        result: str,
        reason: str,
        strategy: str,
        source: str,
    ):
        """
        从当前元数据提取资源信息，写入本次修正使用的历史记录对象。
        """
        try:
            if history is None:
                return

            title = mediainfo.title_year or meta.title or meta.name or "未识别媒体"
            key = f"{mediainfo.type.name}:{mediainfo.tmdb_id}" + hashlib.sha256(title.encode()).hexdigest()[:24]
            history.record(
                media_key=key,
                tmdb_id=mediainfo.tmdb_id,
                title=title,
                resource_title=meta.title or "",
                resource_subtitle=meta.subtitle or "",
                result=result,
                original_range=before,
                final_range=meta.season_episode,
                reason=redact(reason),
                strategy=strategy,
                source=source,
            )
        except Exception:  # noqa: BLE001 -- 历史写入不能中断识别
            logger.error("无法保存动画修正历史记录，请检查插件数据存储")

    def correct_meta(
        self,
        meta: MetaBase,
        mediainfo: MediaInfo,
        *,
        downloadhistory: DownloadHistory | None = None,
        source: str = "unknown",
        history: HistoryStore | None = None,
        manual: bool = False,
    ) -> MetaBase:
        """
        修正目标动画；符合记录条件后才保存本次处理结果。

        :param downloadhistory: 下载历史或字段兼容的只读快照
        :param history: 生产钩子在本次修正开始时捕获的历史记录对象；未传入时使用当前对象
        :param manual: 是否为手动整理任务；手动整理时不被旧下载历史的季集强行覆写
        :return: 原元数据对象；资格检查、修正和历史保存异常均不向外传播
        """
        admitted = False
        before = ""
        result, reason, strategy = "skipped", "", ""
        try:
            if not self.config.enable_correction:
                reason = "元数据修正已关闭"
                return meta
            if not meta or not mediainfo or getattr(getattr(mediainfo, "type", None), "name", None) != "TV":
                reason = "缺少元数据/媒体信息或非电视剧"
                return meta
            if set(mediainfo.genre_ids or []).isdisjoint(settings.ANIME_GENREIDS):
                reason = "非动画媒体"
                return meta
            admitted = True
            before = meta.season_episode
            history = history if history is not None else self.history
            resource_title = downloadhistory.torrent_name if downloadhistory is not None else meta.title or ""
            resource_subtitle = (
                downloadhistory.torrent_description if downloadhistory is not None else meta.subtitle or ""
            )

            if meta.apply_words and any(" >> " in word and " <> " in word for word in meta.apply_words):
                reason = "已应用季集偏移识别词，跳过重复调整"
                return meta

            dl_seasons, _ = (
                self._parse_history_numbers(getattr(downloadhistory, "seasons", None))
                if downloadhistory is not None and not manual
                else ([], False)
            )
            dl_episodes, dl_episodes_contiguous = (
                self._parse_history_numbers(getattr(downloadhistory, "episodes", None))
                if downloadhistory is not None and not manual
                else ([], False)
            )
            has_download_history_range = bool(dl_seasons and dl_episodes)
            file_episodes = list(meta.episode_list or [])
            can_fill_missing_episode = len(dl_seasons) == 1 and len(dl_episodes) == 1
            if not file_episodes and not can_fill_missing_episode:
                reason = "资源未解析出集号，跳过季集修正"
                return meta

            episode_group = str(getattr(mediainfo, "episode_group", "") or "").strip()
            tmdb_mapping: dict[tuple[int, int], tuple[int, int]] = {}
            bypassed = False
            synced_group = ""
            if mediainfo.tmdb_id:
                tmdb_mapping, bypassed, synced_group = self._load_mapping(
                    self.runtime.base_url,
                    mediainfo.tmdb_id,
                    self.runtime.generation,
                    episode_group,
                )
                if not episode_group and synced_group:
                    episode_group = synced_group
                    tmdb_mapping, bypassed, _ = self._load_mapping(
                        self.runtime.base_url,
                        mediainfo.tmdb_id,
                        self.runtime.generation,
                        episode_group,
                    )

            needs_group_rebuild = bool(
                episode_group
                and (
                    not mediainfo.seasons
                    or str(getattr(mediainfo, "episode_group", "") or "").strip() != episode_group
                )
            )
            if (not mediainfo.seasons or needs_group_rebuild) and (
                info := self.chain.tmdb_info(mediainfo.tmdb_id, mtype=mediainfo.type)
            ):
                mediainfo = MediaInfo(tmdb_info=info)
                if episode_group:
                    if not self._apply_episode_group_seasons(mediainfo, episode_group):
                        mediainfo.episode_group = episode_group

            if has_download_history_range and len(dl_seasons) == 1:
                history_fits = (
                    not (bypassed or episode_group)
                    or self._download_history_fits_mediainfo(dl_seasons, dl_episodes, mediainfo)
                )
                # 仅当下载历史与当前单文件一一对应时（单集种子，或集数长度完全一致的单文件多集合并视频）
                # 才整体覆写季集；避免首日多集连播/合集种子的下载历史把每个单集文件全改成 E01-E02 互相覆盖。
                direct_history_match = dl_episodes_contiguous and (
                    (len(dl_episodes) == 1 and len(file_episodes) <= 1)
                    or (len(dl_episodes) > 1 and len(file_episodes) == len(dl_episodes))
                )
                if direct_history_match and (history_fits or not file_episodes):
                    meta.set_season(dl_seasons)
                    meta.set_episode(dl_episodes)
                    result = "changed" if before != meta.season_episode else "unchanged"
                    reason, strategy = "使用下载历史记录的季集值", "download_history"
                    return meta

                # 多集种子包内若单文件本身未写季号且集号落在下载历史相对集范围内（且不与连续映射冲突），
                # 仅安全沿用下载历史的季号，保留当前文件自己的集号。
                dl_episode_set = set(dl_episodes)
                if (
                    len(dl_episodes) > 1
                    and history_fits
                    and getattr(meta, "begin_season", None) is None
                    and file_episodes
                    and all(ep in dl_episode_set for ep in file_episodes)
                    and all(tmdb_mapping.get((1, ep), (1, ep)) == (1, ep) for ep in file_episodes)
                    and (
                        not mediainfo.seasons.get(1)
                        or all(ep <= max(mediainfo.seasons[1]) for ep in file_episodes)
                    )
                ):
                    meta.set_season(dl_seasons)
                    result = "changed" if before != meta.season_episode else "unchanged"
                    reason, strategy = "沿用多集下载历史的季号，保留单文件集号", "download_history_season"
                    return meta

            pubdate = self.patch_manager.get_torrent_pubdate(
                title=resource_title,
                description=resource_subtitle,
            )

            decision = self.use_case.correct(
                meta=meta,
                tmdb_mapping=tmdb_mapping,
                mediainfo=mediainfo,
                publish_date=pubdate,
                source="torrent_pubdate" if pubdate else None,
            )
            source = "torrent_pubdate" if pubdate else source
            result = "skipped" if decision.skipped else "changed" if decision.changed else "unchanged"
            reason = "；".join(decision.reasons)
            if decision.selected_candidate:
                strategy = decision.selected_candidate.strategy
            if decision.changed:
                meta.set_season(decision.final_range.season_list)
                meta.set_episode(decision.final_range.episode_list)
                logger.info(f"{meta.title}, {reason}")
            return meta
        except Exception as error:  # noqa: BLE001 -- 元数据钩子的错误边界
            result, reason = "failed", f"{type(error).__name__}: {redact(str(error))}"
            logger.warning(f"CTMDbA 元数据修正失败：{reason}")
            return meta
        finally:
            if admitted:
                self._record(
                    meta=meta,
                    mediainfo=mediainfo,
                    history=history,
                    before=before,
                    result=result,
                    reason=reason,
                    strategy=strategy,
                    source=source,
                )
