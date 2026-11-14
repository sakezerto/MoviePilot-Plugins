"""选集容错：修正下载器按文件名原始集号严格匹配目标集数导致的选集失败与永久暂停。

MoviePilot 在 ``episodes`` 非空时以暂停方式添加任务，再调下载器的
``_select_download_files`` 选集。原生实现只把文件名解析出的集号与目标集号取子集，
季号从不参与匹配，因此「站点季划分与 TMDB 不一致」（例如站点写 S01E20、订阅要
S02E08）时要么报「未找到目标集数」并把任务永久留在暂停，要么在整包里命中一个
数字相同、季不同的错集。

本插件在插件生命周期内替换 qBittorrent / Transmission 的选集方法，按
严格匹配 → 集号偏移（手填 + 自动学习）→ 唯一视频兜底 → 顺序对位 → 失败降级
的顺序选择文件，并同步修正下载历史的文件明细，避免选集成功后历史里的文件被同
一套原始集号再过滤掉一次。停用后恢复原生实现。
"""
import inspect
import re
from threading import RLock
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from app.log import logger
from app.plugins import _PluginBase

# 被替换的方法名（三个内置下载器中 qbittorrent / transmission 同名同签名）
_METHOD = "_select_download_files"
# 跨插件模块重载保留原始实现
_MARKER = "_episodeselectfallback_original"
# 历史结算方法的包装标记
_HISTORY_METHOD = "_settle_download_success"
_HISTORY_MARKER = "_episodeselectfallback_history_original"
# 需要打补丁的模块与类
_TARGETS = (
    ("qbittorrent", "app.modules.qbittorrent", "QbittorrentModule"),
    ("transmission", "app.modules.transmission", "TransmissionModule"),
)
_HISTORY_TARGET = ("app.chain.download.history", "DownloadHistoryOwner")
# 期望的选集方法参数名，签名变化时拒绝安装而不是带着错误签名运行
_EXPECTED_PARAMS = ("server", "torrent_hash", "episodes", "custom_words")
_ON_FAILURE_KEEP_PAUSED = "keep_paused"
_ON_FAILURE_RESUME_ALL = "resume_all"
_LOCK = RLock()
# 哈希 → (写入时间, 选中文件 basename 集合)，供下载历史包装使用；有界并加锁
_SELECTED: Dict[str, Tuple[float, Set[str]]] = {}
_SELECTED_LIMIT = 200
# 最近一次的容错记录，仅内存，供插件详情页展示
_RECORDS: List[Dict[str, Any]] = []
_RECORDS_LIMIT = 50


def _now() -> float:
    """返回当前时间戳，测试可替换。"""
    import time
    return time.time()


def _remember_selected(torrent_hash: str, names: Iterable[str]) -> None:
    """记录本次选中的文件名，供下载历史包装按哈希取用。"""
    with _LOCK:
        _SELECTED[torrent_hash] = (_now(), {str(name) for name in names if name})
        if len(_SELECTED) > _SELECTED_LIMIT:
            # 按时间淘汰最早的记录，避免插件长期运行后无限增长
            for key in sorted(_SELECTED, key=lambda item: _SELECTED[item][0])[:len(_SELECTED) - _SELECTED_LIMIT]:
                _SELECTED.pop(key, None)


def _pop_selected(torrent_hash: str) -> Optional[Set[str]]:
    """取出并移除指定哈希的选中文件名集合；超过 30 分钟的记录视为失效。"""
    with _LOCK:
        item = _SELECTED.pop(torrent_hash, None)
    if not item:
        return None
    created_at, names = item
    if _now() - created_at > 1800:
        return None
    return names


def _record(kind: str, torrent_hash: str, strategy: str, detail: str) -> None:
    """追加一条容错记录并在详情页展示。"""
    import time
    with _LOCK:
        _RECORDS.append({
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "downloader": kind,
            "hash": (torrent_hash or "")[:12],
            "strategy": strategy,
            "detail": detail,
        })
        del _RECORDS[:-_RECORDS_LIMIT]


def _media_extensions() -> Set[str]:
    """读取媒体文件后缀集合，读取失败时退回常见视频后缀。"""
    try:
        from app.runtime.settings import get_runtime_setting
        extensions = get_runtime_setting("RMT_MEDIAEXT", None) or []
        result = {str(item).lower() for item in extensions}
        if result:
            return result
    except Exception as err:
        logger.debug(f"[选集容错] 读取媒体后缀失败，使用内置列表：{err}")
    return {".mp4", ".mkv", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv", ".webm", ".iso", ".rmvb", ".mpg", ".mpeg"}


def _file_meta(name: str, custom_words: Optional[str]) -> Any:
    """按来源识别词解析文件名元数据，解析失败时返回 None。"""
    try:
        from app.domain.metainfo import MetaInfo
        return MetaInfo(name, custom_words=custom_words.splitlines() if custom_words else [])
    except Exception as err:
        logger.debug(f"[选集容错] 解析文件名失败：{name} - {err}")
        return None


def _episodes_of(name: str, custom_words: Optional[str]) -> Set[int]:
    """返回文件名中的集号集合。"""
    meta = _file_meta(name, custom_words)
    if meta is None:
        return set()
    try:
        return {int(item) for item in (meta.episode_list or [])}
    except (TypeError, ValueError):
        return set()


def _parse_offset_rules(raw: Any) -> List[Tuple[List[str], int]]:
    """解析手填偏移规则，每行 ``关键词 = 偏移``，关键词可用 ``|`` 分隔。"""
    rules: List[Tuple[List[str], int]] = []
    if not isinstance(raw, str):
        return rules
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keyword_part, _, offset_part = line.partition("=")
        offset_text = offset_part.strip()
        if not re.fullmatch(r"-?[0-9]+", offset_text):
            logger.warning(f"[选集容错] 忽略无法解析的偏移规则：{line}")
            continue
        keywords = [item.strip().lower() for item in keyword_part.split("|") if item.strip()]
        if keywords:
            rules.append((keywords, int(offset_text)))
    return rules


def _match_offset(rules: Sequence[Tuple[List[str], int]], haystack: str) -> Optional[int]:
    """按关键词在给定文本中查找偏移，命中多条时取第一条。"""
    text = (haystack or "").lower()
    for keywords, offset in rules:
        if any(keyword in text for keyword in keywords):
            return offset
    return None


def _plan(
        files: Sequence[Tuple[int, str, bool]],
        episodes: Set[int],
        offsets: Sequence[Tuple[List[str], int]],
        haystack: str,
        custom_words: Optional[str] = None,
        keep_aux: bool = True,
        sequential: bool = False,
        on_failure: str = _ON_FAILURE_RESUME_ALL,
) -> Tuple[List[int], List[int], Set[int], str, Optional[int]]:
    """计算选集方案。

    策略顺序固定为：集号偏移 → 严格匹配 → 唯一视频兜底 → 顺序对位 → 失败降级。
    已知偏移必须优先于严格匹配：站点按 S01 连续编号时整包里存在 ``S01E08``，
    严格匹配会命中这个数字相同、季不同的错集；而偏移换算后再严格匹配仍然
    覆盖「规则存在但该资源其实是正常编号」的场景。

    :param files: (文件索引, 文件名 basename, 是否视频)
    :param episodes: 目标集号集合
    :param offsets: (关键词列表, 偏移) 规则，偏移 = 文件集号 - 目标集号
    :param haystack: 用于匹配偏移关键词的文本（种子名等）
    :param custom_words: 来源识别词，解析文件名集号时必须与订阅一致
    :param keep_aux: 是否保留无集号的非视频附属文件
    :param sequential: 是否启用顺序对位兜底
    :param on_failure: 所有策略都失败时的处理方式
    :return: 需要下载的索引、不下载的索引、已覆盖目标集、命中策略、命中偏移
    """
    parsed: List[Tuple[int, str, bool, Set[int]]] = [
        (file_id, name, is_video, _episodes_of(name, custom_words)) for file_id, name, is_video in files
    ]
    videos = [(file_id, name, file_eps) for file_id, name, is_video, file_eps in parsed if is_video]
    offset = _match_offset(offsets, haystack)

    def build(selected: Set[int], matched: Set[int]) -> Tuple[List[int], List[int]]:
        """按已选索引生成 wanted/unwanted，并保留附属文件。"""
        wanted: List[int] = []
        unwanted: List[int] = []
        # 已选文件的集号集合，用于判断带集号的附属文件（如 Show.S01E20.ass）是否同一集
        selected_eps = {ep for file_id, _name, _video, file_eps in parsed
                        if file_id in selected for ep in file_eps}
        reference = selected_eps | set(episodes)
        for file_id, _name, is_video, file_eps in parsed:
            if file_id in selected:
                wanted.append(file_id)
            elif not file_eps and not is_video and keep_aux:
                # 字幕、字体包、NFO 等无集号附件保持下载，缺字体特效字幕会渲染异常
                wanted.append(file_id)
            elif not is_video and file_eps.intersection(reference):
                # 带集号的字幕/音轨跟着同集视频一起下载，否则选中了视频却没有字幕
                wanted.append(file_id)
            else:
                unwanted.append(file_id)
        return wanted, unwanted

    # 策略一：集号偏移（仅在关键词命中时启用，优先于严格匹配，避免命中间号错季）
    if offset is not None:
        shifted_ids: Set[int] = set()
        shifted_matched: Set[int] = set()
        for file_id, _name, file_eps in videos:
            shifted = {ep - offset for ep in file_eps}
            if shifted and shifted.issubset(episodes):
                shifted_ids.add(file_id)
                shifted_matched.update(shifted)
        if shifted_ids and episodes.issubset(shifted_matched):
            wanted, unwanted = build(shifted_ids, shifted_matched)
            return wanted, unwanted, shifted_matched, f"集号偏移 {offset}", offset

    # 策略二：严格匹配，视频集号与目标集有交集即覆盖（多集文件允许连带下载）
    strict: Set[int] = set()
    matched: Set[int] = set()
    for file_id, _name, file_eps in videos:
        if file_eps.intersection(episodes):
            strict.add(file_id)
            matched.update(file_eps)
    if episodes.issubset(matched):
        wanted, unwanted = build(strict, matched)
        return wanted, unwanted, matched, "严格匹配", None

    # 策略三：唯一视频兜底，只请求一集且种子内只有一个单集或无集号视频
    if len(episodes) == 1 and len(videos) == 1 and len(videos[0][2]) <= 1:
        file_id, _name, file_eps = videos[0]
        wanted, unwanted = build({file_id}, set(episodes))
        return wanted, unwanted, set(episodes), "唯一视频兜底", None

    # 策略四：顺序对位，目标集升序与单集视频升序一一配对
    if sequential and len(episodes) > 1:
        candidates = [(file_id, file_eps) for file_id, _name, file_eps in videos if len(file_eps) <= 1]
        if len(candidates) == len(episodes):
            ordered = sorted(candidates, key=lambda item: (min(item[1]) if item[1] else -1, item[0]))
            pairs = dict(zip(sorted(episodes), [file_id for file_id, _eps in ordered]))
            wanted, unwanted = build(set(pairs.values()), set(episodes))
            return wanted, unwanted, set(episodes), "顺序对位", None

    # 失败降级：整包下载，不再把任务留在暂停
    if on_failure == _ON_FAILURE_RESUME_ALL:
        all_video = {file_id for file_id, _name, _eps in videos}
        wanted, unwanted = build(all_video, set())
        return wanted, unwanted, {ep for _id, _n, file_eps in videos for ep in file_eps}, "整包下载", None

    return [], [], set(), "未命中", offset


def _learn_offset(torrent_name: str, file_eps: Set[int], target: Set[int]) -> Optional[int]:
    """唯一视频兜底命中且集号不等时，推导可复用的集号偏移。"""
    if len(file_eps) != 1 or len(target) != 1:
        return None
    file_ep = next(iter(file_eps))
    target_ep = next(iter(target))
    if file_ep == target_ep:
        return None
    offset = file_ep - target_ep
    keyword = (torrent_name or "").strip().lower()
    if not keyword:
        return None
    meta = _file_meta(torrent_name, None)
    name = str(getattr(meta, "name", "") or "").strip().lower() if meta else ""
    return offset if (name or keyword) else None


class EpisodeSelectFallback(_PluginBase):
    """在插件生命周期内替换下载器选集方法，并在停止时恢复。"""
    plugin_name = "选集容错"
    plugin_desc = "修正站点季划分与 TMDB 不一致时的选集失败：集号偏移、唯一视频兜底与失败降级。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.0"
    plugin_author = "sakezerto"
    author_url = "https://github.com/sakezerto"
    plugin_config_prefix = "episodeselectfallback_"
    plugin_order = 30
    auth_level = 1

    def __init__(self) -> None:
        """声明补丁状态容器。"""
        super().__init__()
        self._config: Dict[str, Any] = {}
        self._patched: Dict[str, Any] = {}
        self._error = ""

    # ------------------------------------------------------------------ 配置

    @staticmethod
    def _normalize_config(config: Any) -> Dict[str, Any]:
        """归一化配置，缺失项使用安全默认值。"""
        config = config if isinstance(config, dict) else {}
        downloader = config.get("downloader")
        if isinstance(downloader, str):
            downloader = [downloader]
        downloader = [str(item) for item in downloader] if isinstance(downloader, list) else []
        downloader = [item for item in downloader if item in ("qbittorrent", "transmission")]
        on_failure = str(config.get("on_failure") or _ON_FAILURE_RESUME_ALL)
        if on_failure not in (_ON_FAILURE_KEEP_PAUSED, _ON_FAILURE_RESUME_ALL):
            on_failure = _ON_FAILURE_RESUME_ALL
        return {
            "enabled": config.get("enabled", True) is True,
            "keep_aux": config.get("keep_aux", True) is True,
            "learn_offset": config.get("learn_offset", True) is True,
            "sequential": config.get("sequential", False) is True,
            "on_failure": on_failure,
            "offset_rules": str(config.get("offset_rules") or ""),
            "downloader": downloader or ["qbittorrent", "transmission"],
        }

    def _offset_rules(self) -> List[Tuple[List[str], int]]:
        """合并手填规则与自动学习到的偏移，手填优先。"""
        rules = _parse_offset_rules(self._config.get("offset_rules"))
        learned = self.get_data("offsets") if self._config.get("learn_offset") else None
        if isinstance(learned, list):
            for item in learned:
                if not isinstance(item, dict):
                    continue
                keyword = str(item.get("keyword") or "").strip().lower()
                offset = item.get("offset")
                if keyword and isinstance(offset, int) and not isinstance(offset, bool):
                    rules.append(([keyword], offset))
        return rules

    def _store_offset(self, keyword: str, offset: int) -> None:
        """保存自动学习到的偏移，按关键词去重并保留最近 100 条。"""
        learned = self.get_data("offsets")
        learned = [item for item in learned if isinstance(item, dict)] if isinstance(learned, list) else []
        learned = [item for item in learned if str(item.get("keyword") or "") != keyword]
        import time
        learned.append({"keyword": keyword, "offset": offset,
                        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())})
        self.save_data("offsets", learned[-100:])

    # ------------------------------------------------------------------ 补丁

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """按最新配置重装补丁；先摘旧补丁再装，避免重复包裹。"""
        with _LOCK:
            self.stop_service()
            self._error = ""
            self._config = self._normalize_config(config if config is not None else self.get_config())
            if not self._config.get("enabled"):
                logger.info("[选集容错] 未启用，保持 MoviePilot 原生选集逻辑")
                return
            try:
                self._install_all()
            except Exception as exc:
                self._error = f"无法应用选集补丁（{type(exc).__name__}）：{exc}"
                logger.error(f"[选集容错] 启用失败：{self._error}")
                self._patched.clear()

    def _install_all(self) -> None:
        """安装所有已选下载器的选集补丁与下载历史包装。"""
        selected = self._config.get("downloader") or []
        errors: List[str] = []
        for kind, module_name, class_name in _TARGETS:
            if kind not in selected:
                continue
            try:
                self._install(kind, module_name, class_name)
            except Exception as exc:
                errors.append(f"{kind}: {type(exc).__name__} {exc}")
                logger.error(f"[选集容错] {kind} 选集补丁安装失败：{exc}")
        if not self._patched:
            raise RuntimeError("；".join(errors) or "没有可用的下载器模块")
        try:
            self._install_history()
        except Exception as exc:
            # 历史包装失败不影响选集本身，但要提示历史文件明细可能被原始集号过滤
            errors.append(f"history: {type(exc).__name__} {exc}")
            logger.error(f"[选集容错] 下载历史包装安装失败：{exc}")
        self._error = "；".join(errors)
        if self._patched:
            logger.info(f"[选集容错] 已启用：{', '.join(sorted(self._patched))}")

    def _install(self, kind: str, module_name: str, class_name: str) -> None:
        """替换单个下载器模块的选集方法。"""
        from importlib import import_module
        module = import_module(module_name)
        target = getattr(module, class_name)
        current = inspect.getattr_static(target, _METHOD)
        if isinstance(current, staticmethod):
            func = current.__func__
        elif inspect.isfunction(current):
            func = current
        else:
            raise RuntimeError(f"{class_name}.{_METHOD} 已不是静态方法")
        names = [item for item in inspect.signature(func).parameters]
        if tuple(names[:len(_EXPECTED_PARAMS)]) != _EXPECTED_PARAMS:
            raise RuntimeError(f"{class_name}.{_METHOD} 签名已变化：{names}")
        original = getattr(func, _MARKER, func)
        replacement = self._build_replacement(kind, original)
        setattr(replacement, _MARKER, original)
        setattr(target, _METHOD, staticmethod(replacement))
        self._patched[kind] = (target, staticmethod(replacement))

    def _install_history(self) -> None:
        """包装下载历史结算，按哈希把文件明细收敛到实际选中的文件。"""
        from importlib import import_module
        module_name, class_name = _HISTORY_TARGET
        target = getattr(import_module(module_name), class_name)
        current = inspect.getattr_static(target, _HISTORY_METHOD)
        func = current.__func__ if isinstance(current, staticmethod) else current
        if not callable(func):
            raise RuntimeError(f"{class_name}.{_HISTORY_METHOD} 不可调用")
        original = getattr(func, _HISTORY_MARKER, None)
        if original is None:
            params = [item for item in inspect.signature(func).parameters]
            if "file_list" not in params or "episodes" not in params:
                raise RuntimeError(f"{class_name}.{_HISTORY_METHOD} 参数已变化：{params}")
            original = func
            wrapper = self._build_history_wrapper(original)
            setattr(wrapper, _HISTORY_MARKER, original)
            setattr(target, _HISTORY_METHOD, wrapper)
            self._patched["history"] = (target, wrapper)
        else:
            self._patched["history"] = (target, getattr(target, _HISTORY_METHOD, None))

    def _build_history_wrapper(self, original: Any) -> Any:
        """生成下载历史结算包装函数。"""
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                names = _pop_selected(str(kwargs.get("download_hash") or ""))
                file_list = kwargs.get("file_list")
                if names is not None and isinstance(file_list, list):
                    from pathlib import Path
                    narrowed = [item for item in file_list if Path(str(item)).name in names]
                    if narrowed:
                        kwargs["file_list"] = narrowed
                        # 历史会按原始集号再过滤一次文件明细，选集已命中时不再让它二次筛选
                        kwargs["episodes"] = None
                        logger.info(f"[选集容错] 下载历史按选集结果收敛到 {len(narrowed)} 个文件")
            except Exception as err:
                logger.warning(f"[选集容错] 修正下载历史文件明细失败，按原逻辑继续：{err}")
            return original(*args, **kwargs)
        return wrapper

    def _build_replacement(self, kind: str, original: Any) -> Any:
        """生成指定下载器的选集替换函数。"""
        plugin = self

        def replacement(server: Any, torrent_hash: str, episodes: Set[int],
                        custom_words: Optional[str]) -> Tuple[bool, str]:
            """按容错策略选集并在成功后启动任务。"""
            if not episodes:
                return original(server, torrent_hash, episodes, custom_words)
            try:
                return plugin._select(kind, server, torrent_hash, set(episodes), custom_words, original)
            except Exception as err:
                logger.error(f"[选集容错] {kind} 选集容错处理异常，回退原生逻辑：{err}")
                return original(server, torrent_hash, episodes, custom_words)
        return replacement

    # ------------------------------------------------------------------ 选集

    def _client_files(self, kind: str, server: Any, torrent_hash: str) -> Optional[List[Tuple[int, str]]]:
        """读取任务文件清单，统一成 (索引, basename)。"""
        from pathlib import Path
        torrent_files = None
        for attempt in range(3):
            try:
                if kind == "qbittorrent":
                    # 与原生一致：磁力取元数据可能要等一会，重试次数不能比原生少
                    torrent_files = server.get_files(torrent_hash, retry=5, interval=1)
                else:
                    torrent_files = server.get_files(torrent_hash)
            except Exception as err:
                logger.debug(f"[选集容错] 读取文件清单失败（第 {attempt + 1} 次）：{err}")
                torrent_files = None
            if torrent_files:
                break
        if not torrent_files:
            return None
        result: List[Tuple[int, str]] = []
        try:
            for item in torrent_files:
                if kind == "qbittorrent":
                    file_id, name = item.get("id"), item.get("name")
                else:
                    file_id, name = item.id, item.name
                if file_id is None or not name:
                    continue
                result.append((int(file_id), Path(str(name)).name))
        finally:
            try:
                torrent_files.clear()
            except Exception:
                pass
        return result

    def _torrent_name(self, kind: str, server: Any, torrent_hash: str) -> str:
        """读取任务名称，用于偏移规则的关键词匹配与自动学习。"""
        try:
            torrents, error = server.get_torrents(ids=torrent_hash)
            if error or not torrents:
                return ""
            first = torrents[0]
            return str(first.get("name") if kind == "qbittorrent" else getattr(first, "name", "")).strip()
        except Exception as err:
            logger.debug(f"[选集容错] 读取任务名称失败：{err}")
            return ""

    def _apply(self, kind: str, server: Any, torrent_hash: str,
               wanted: List[int], unwanted: List[int]) -> Optional[str]:
        """设置文件优先级，返回失败说明。"""
        if kind == "qbittorrent":
            if unwanted and not server.set_files(torrent_hash=torrent_hash, file_ids=unwanted, priority=0):
                return "文件优先级设置未确认"
            if wanted and not server.set_files(torrent_hash=torrent_hash, file_ids=wanted, priority=1):
                return "目标文件优先级设置未确认"
            return None
        if not server.set_files(torrent_hash, wanted) or not server.set_unwanted_files(torrent_hash, unwanted):
            return "文件选择设置未确认"
        return None

    def _start(self, kind: str, server: Any, torrent_hash: str) -> bool:
        """启动任务，qBittorrent 跟随强制启动开关。"""
        try:
            if kind == "qbittorrent":
                started = (
                    server.torrents_set_force_start(torrent_hash)
                    if server.is_force_resume() else server.start_torrents(torrent_hash)
                )
                if not started and server.is_force_resume():
                    # 强制启动开关打开但请求未确认时，退回普通启动，避免任务卡在暂停
                    started = server.start_torrents(torrent_hash)
                return bool(started)
            return bool(server.ensure_torrent_state(torrent_hash, paused=False))
        except Exception as err:
            logger.error(f"[选集容错] 启动任务失败：{err}")
            return False

    def _select(self, kind: str, server: Any, torrent_hash: str, episodes: Set[int],
                custom_words: Optional[str], original: Any) -> Tuple[bool, str]:
        """执行容错选集。"""
        failure = f"选集失败，任务 {torrent_hash} 保持暂停，请在下载器检查"
        files = self._client_files(kind, server, torrent_hash)
        if not files:
            # 文件清单读不到时交给原生逻辑处理（含磁力取元数据等分支）
            return original(server, torrent_hash, episodes, custom_words)
        extensions = _media_extensions()
        from pathlib import Path
        entries = [(file_id, name, Path(name).suffix.lower() in extensions) for file_id, name in files]
        torrent_name = self._torrent_name(kind, server, torrent_hash)
        rules = self._offset_rules()
        wanted, unwanted, matched, strategy, offset = _plan(
            entries, episodes, rules, torrent_name or " ".join(name for _id, name, _v in entries),
            custom_words=custom_words,
            keep_aux=self._config.get("keep_aux", True),
            sequential=self._config.get("sequential", False),
            on_failure=self._config.get("on_failure", _ON_FAILURE_RESUME_ALL),
        )
        if not wanted and strategy == "未命中":
            # 保持原生行为，让失败原因与提示文案完全一致
            return original(server, torrent_hash, episodes, custom_words)

        # 原生流程在添加任务时就已暂停；Transmission 需要确认状态后才能改文件优先级
        if kind != "qbittorrent":
            try:
                server.ensure_torrent_state(torrent_hash, paused=True)
            except Exception as err:
                logger.warning(f"[选集容错] 任务 {torrent_hash} 暂停状态未确认：{err}")
        error = self._apply(kind, server, torrent_hash, wanted, unwanted)
        if error:
            return False, f"{failure}：{error}"
        if not self._start(kind, server, torrent_hash):
            try:
                if kind == "qbittorrent":
                    server.stop_torrents(torrent_hash)
            except Exception as err:
                logger.warning(f"[选集容错] 启动失败后请求暂停异常：{err}")
            return False, f"{failure}：启动任务未确认，未记录成功"

        selected_names = {name for file_id, name, _video in entries if file_id in set(wanted)}
        _remember_selected(torrent_hash, selected_names)
        if strategy == "唯一视频兜底" and self._config.get("learn_offset") and selected_names:
            # 唯一视频兜底命中且集号不等时，把差值记成可复用的偏移
            file_eps = _episodes_of(next(iter(selected_names)), custom_words)
            learned = _learn_offset(torrent_name, file_eps, episodes)
            if learned is not None:
                meta = _file_meta(torrent_name, None) if torrent_name else None
                normalized = str(getattr(meta, "name", "") or "").strip().lower() if meta else ""
                keyword = normalized or (torrent_name or "").strip().lower()
                if keyword:
                    self._store_offset(keyword, learned)
                    logger.info(f"[选集容错] 已学习集号偏移：{keyword} = {learned}")
        _record(kind, torrent_hash, strategy,
                f"目标 {sorted(episodes)}，选用 {len(wanted)} 个文件"
                + (f"，偏移 {offset}" if offset is not None else ""))
        logger.info(f"[选集容错] {kind} {torrent_hash} 选集成功：{strategy}，目标 {sorted(episodes)}，"
                    f"已选 {len(wanted)} 个文件")
        if strategy == "整包下载":
            # 未能定位目标集，退回整包下载并明确告知，避免误以为已按集选集
            return True, f"添加下载成功，未找到目标集数 {sorted(episodes)}，已改为下载整包"
        return True, f"添加下载成功，已选择集数：{sorted(matched or episodes)}"

    # ------------------------------------------------------------------ 生命周期

    def stop_service(self) -> None:
        """恢复原始方法；只在自己安装的替换体仍生效时还原。"""
        with _LOCK:
            for key, item in list(self._patched.items()):
                try:
                    target, current = item
                    if key == "history":
                        marker = _HISTORY_MARKER
                        installed = inspect.getattr_static(target, _HISTORY_METHOD, None)
                        installed = installed.__func__ if isinstance(installed, staticmethod) else installed
                        original = getattr(installed, marker, None) if installed else None
                        if original is not None and installed is current:
                            setattr(target, _HISTORY_METHOD, original)
                            logger.info("[选集容错] 已恢复原始下载历史结算方法")
                        elif installed is not current:
                            logger.warning("[选集容错] 下载历史方法已被其他代码替换，未覆盖该方法")
                        continue
                    installed = inspect.getattr_static(target, _METHOD, None)
                    installed = installed.__func__ if isinstance(installed, staticmethod) else installed
                    if installed is not None and installed is getattr(current, "__func__", current):
                        original = getattr(installed, _MARKER, None)
                        if original is not None:
                            setattr(target, _METHOD, staticmethod(original))
                            logger.info(f"[选集容错] 已恢复 {key} 原始选集方法")
                    else:
                        logger.warning(f"[选集容错] {key} 选集方法已被其他代码替换，未覆盖该方法")
                except Exception as err:
                    logger.warning(f"[选集容错] 恢复 {key} 补丁失败：{err}")
            self._patched.clear()

    def get_state(self) -> bool:
        """返回是否至少有一个选集补丁生效。"""
        for key, item in self._patched.items():
            if key == "history":
                continue
            target, current = item
            installed = inspect.getattr_static(target, _METHOD, None)
            installed = installed.__func__ if isinstance(installed, staticmethod) else installed
            if installed is not None and installed is getattr(current, "__func__", current):
                return True
        return False

    def _guard(self) -> None:
        """定时检查补丁是否仍在，模块重载丢失后重新安装。"""
        if not self._config.get("enabled"):
            return
        if self.get_state():
            return
        logger.warning("[选集容错] 选集补丁已丢失，正在重新安装")
        try:
            self._install_all()
        except Exception as err:
            logger.error(f"[选集容错] 重新安装补丁失败：{err}")

    def get_service(self) -> List[Dict[str, Any]]:
        """注册补丁守护服务。"""
        return [{
            "id": "EpisodeSelectFallbackGuard",
            "name": "选集容错补丁守护",
            "trigger": "interval",
            "func": self._guard,
            "kwargs": {"minutes": 10},
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        """本插件不注册 API。"""
        return []

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """本插件不注册远程命令。"""
        return []

    # ------------------------------------------------------------------ 页面

    def get_form(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """返回分区卡片式配置页。"""
        return [{"component": "VForm", "content": [
            {"component": "VCard", "props": {
                "variant": "tonal", "color": "primary", "rounded": "lg", "class": "mb-4"},
             "content": [{"component": "VCardText", "content": [
                 {"component": "div", "props": {"class": "text-h6 font-weight-bold mb-1"},
                  "text": "选集容错"},
                 {"component": "div", "props": {"class": "text-body-2 mb-3"},
                  "text": "让下载器选集不再只按文件名原始集号硬比目标集数。"},
                 {"component": "VSwitch", "props": {
                     "model": "enabled", "label": "启用选集容错", "color": "primary",
                     "inset": True, "hide-details": True, "class": "mt-0"}}
             ]}]},
            {"component": "VCard", "props": {
                "variant": "outlined", "rounded": "lg", "class": "mb-4"},
             "content": [{"component": "VCardText", "content": [
                 {"component": "div", "props": {"class": "text-subtitle-1 font-weight-bold mb-1"},
                  "text": "匹配策略"},
                 {"component": "div", "props": {"class": "text-body-2 text-medium-emphasis mb-4"},
                  "text": "按严格匹配 → 集号偏移 → 唯一视频兜底 → 顺序对位 → 失败降级 依次尝试。"},
                 {"component": "VRow", "content": [
                     {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                         {"component": "VTextarea", "props": {
                             "model": "offset_rules", "label": "集号偏移规则", "rows": 4,
                             "variant": "outlined", "density": "comfortable", "color": "primary",
                             "placeholder": "野生的大魔王 = 12\n某部番|另一个别名 = -5",
                             "hint": "每行“关键词 = 偏移”，偏移 = 文件集号 − 目标集号；关键词用 | 分隔，任一命中即生效。",
                             "persistent-hint": True}}
                     ]},
                     {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                         {"component": "VSelect", "props": {
                             "model": "on_failure", "label": "全部策略失败时", "variant": "outlined",
                             "density": "comfortable", "color": "primary",
                             "items": [
                                 {"title": "整包下载（不再卡暂停）", "value": "resume_all"},
                                 {"title": "保持暂停（原生逻辑）", "value": "keep_paused"}],
                             "hint": "整包下载会选中全部视频文件并启动任务，避免任务永久停在暂停。",
                             "persistent-hint": True}},
                         {"component": "VSelect", "props": {
                             "model": "downloader", "label": "生效的下载器", "multiple": True,
                             "chips": True, "variant": "outlined", "density": "comfortable",
                             "color": "primary",
                             "items": [
                                 {"title": "qBittorrent", "value": "qbittorrent"},
                                 {"title": "Transmission", "value": "transmission"}]}}
                     ]}
                 ]},
                 {"component": "VRow", "content": [
                     {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                         {"component": "VSwitch", "props": {
                             "model": "keep_aux", "label": "保留附属文件", "color": "primary",
                             "hide-details": True}}
                     ]},
                     {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                         {"component": "VSwitch", "props": {
                             "model": "learn_offset", "label": "自动学习集号偏移", "color": "primary",
                             "hide-details": True}}
                     ]},
                     {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                         {"component": "VSwitch", "props": {
                             "model": "sequential", "label": "启用顺序对位", "color": "primary",
                             "hide-details": True}}
                     ]}
                 ]},
                 {"component": "div", "props": {"class": "text-caption text-medium-emphasis mt-3"},
                  "text": "保留附属文件会一并下载字幕、字体包、NFO 等无集号文件；顺序对位仅在目标集数与单集视频数相等时生效。"}
             ]}]},
            {"component": "VAlert", "props": {
                "type": "info", "variant": "tonal", "rounded": "lg", "class": "mb-4",
                "title": "为什么要偏移",
                "text": "站点按自己的季度连续编号时，S01E20 可能对应订阅里的 S02E08：偏移 = 20 − 8 = 12。"}},
            {"component": "VAlert", "props": {
                "type": "warning", "variant": "tonal", "rounded": "lg", "class": "mb-4",
                "title": "运行时补丁",
                "text": "插件替换下载器与下载历史的同名方法。MoviePilot 升级后如方法签名变化，需要重新适配。"}},
            {"component": "VExpansionPanels", "props": {"variant": "accordion"}, "content": [
                {"component": "VExpansionPanel", "content": [
                    {"component": "VExpansionPanelTitle", "text": "策略说明"},
                    {"component": "VExpansionPanelText", "content": [
                        {"component": "div", "props": {"class": "text-body-2 mb-2"},
                         "text": "严格匹配：文件集号是目标集号的子集，与原生逻辑一致。"},
                        {"component": "div", "props": {"class": "text-body-2 mb-2"},
                         "text": "集号偏移：文件集号减去偏移落在目标集号内，用于站点与 TMDB 季划分不一致。"},
                        {"component": "div", "props": {"class": "text-body-2 mb-2"},
                         "text": "唯一视频兜底：只要 1 集且种子内只有一个视频文件时选中它。"},
                        {"component": "div", "props": {"class": "text-body-2 text-medium-emphasis"},
                         "text": "顺序对位：目标集升序与单集视频升序一一配对，适用于整包按时间顺序排列且集号不可信的站点。"}
                    ]}
                ]}
            ]}
        ]}], {
            "enabled": True,
            "keep_aux": True,
            "learn_offset": True,
            "sequential": False,
            "on_failure": "resume_all",
            "offset_rules": "",
            "downloader": ["qbittorrent", "transmission"],
        }

    def get_page(self) -> List[Dict[str, Any]]:
        """显示补丁状态、已学习偏移与最近容错记录。"""
        error = self._error
        active = self.get_state()
        learned = self.get_data("offsets")
        learned = learned if isinstance(learned, list) else []
        with _LOCK:
            records = list(reversed(_RECORDS[-10:]))
        content: List[Dict[str, Any]] = [
            {"component": "VAlert", "props": {
                "type": "error" if error else ("success" if active else "info"),
                "variant": "tonal", "rounded": "lg", "class": "mb-4",
                "title": "需要检查兼容性" if error else ("选集容错已生效" if active else "选集容错未启用"),
                "text": error or (
                    f"已替换：{', '.join(sorted(self._patched))}。" if active
                    else "可在插件配置中启用，并选择生效的下载器。")}},
            {"component": "VCard", "props": {"variant": "outlined", "rounded": "lg", "class": "mb-4"},
             "content": [{"component": "VCardText", "content": [
                 {"component": "div", "props": {"class": "text-subtitle-1 font-weight-bold mb-2"},
                  "text": f"自动学习的集号偏移（{len(learned)} 条）"},
                 {"component": "div", "props": {"class": "text-body-2"},
                  "text": "；".join(f"{item.get('keyword')} = {item.get('offset')}"
                                   for item in learned[-10:] if isinstance(item, dict)) or "暂无"}
             ]}]},
        ]
        if records:
            content.append(
                {"component": "VCard", "props": {"variant": "outlined", "rounded": "lg"},
                 "content": [{"component": "VCardText", "content": [
                     {"component": "div", "props": {"class": "text-subtitle-1 font-weight-bold mb-2"},
                      "text": "最近容错记录"},
                     *[{"component": "div", "props": {"class": "text-body-2"},
                        "text": f"{item['time']} · {item['downloader']} · {item['hash']} · "
                                f"{item['strategy']} · {item['detail']}"} for item in records],
                 ]}]})
        return content
