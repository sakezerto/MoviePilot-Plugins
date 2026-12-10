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
    ) -> MetaBase:
        """
        修正目标动画；符合记录条件后才保存本次处理结果。

        :param downloadhistory: 下载历史或字段兼容的只读快照
        :param history: 生产钩子在本次修正开始时捕获的历史记录对象；未传入时使用当前对象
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

            has_download_history_range = bool(
                downloadhistory is not None
                and getattr(downloadhistory, "seasons", None)
                and getattr(downloadhistory, "episodes", None)
            )
            if not has_download_history_range and not meta.episode_list:
                reason = "资源未解析出集号，跳过季集修正"
                return meta

            episode_group = str(getattr(mediainfo, "episode_group", "") or "").strip()
            tmdb_mapping: dict[tuple[int, int], tuple[int, int]] = {}
            bypassed = False
            if mediainfo.tmdb_id:
                tmdb_mapping, bypassed, _ = self._load_mapping(
                    self.runtime.base_url,
                    mediainfo.tmdb_id,
                    self.runtime.generation,
                    episode_group,
                )

            if not mediainfo.seasons and (info := self.chain.tmdb_info(mediainfo.tmdb_id, mtype=mediainfo.type)):
                mediainfo = MediaInfo(tmdb_info=info)
                if episode_group and not getattr(mediainfo, "episode_group", None):
                    mediainfo.episode_group = episode_group

            if has_download_history_range:
                dl_seasons = [int(x) for x in re.findall(r"\d+", downloadhistory.seasons)]
                dl_episodes = [int(x) for x in re.findall(r"\d+", downloadhistory.episodes)]
                if (
                    not (bypassed or episode_group)
                    or self._download_history_fits_mediainfo(dl_seasons, dl_episodes, mediainfo)
                    or not meta.episode_list
                ):
                    meta.set_season(dl_seasons)
                    meta.set_episode(dl_episodes)
                    result = "changed" if before != meta.season_episode else "unchanged"
                    reason, strategy = "使用下载历史记录的季集值", "download_history"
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
