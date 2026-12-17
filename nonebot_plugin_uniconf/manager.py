import asyncio
import copy
import importlib
import inspect
import os
import pickle
import re
import sys
from abc import ABC
from asyncio import Lock, Task
from collections import defaultdict
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, Generic, get_type_hints

import aiofiles
import tomli
import tomli_w
import watchfiles
from nonebot import logger
from nonebot.plugin import Plugin, get_plugin_by_module_name
from nonebot_plugin_localstore import get_config_dir  # type: ignore

from .types import BMODEL_T, CALLBACK_TYPE, FILTER_TYPE, T

_SKIPPED_MODULE_ROOTS = {"nonebot_plugin_localstore", __name__.split(".", maxsplit=1)[0]}


def _get_caller_plugin() -> Plugin:
    """推断调用方插件，跳过 uniconf 与 localstore 自身的栈帧。

    localstore 的 ``_try_get_caller_plugin`` 只跳过它自己的模块，直接复用会让
    manager.py 所在的 ``nonebot_plugin_uniconf`` 先被认成调用方，owner 永远是
    uniconf 本身。
    """
    frame = inspect.currentframe()
    try:
        frame = frame.f_back if frame is not None else None
        while frame is not None:
            # 有些执行帧（如 exec/eval 生成）的 globals 里没有 __name__，跳过即可
            module_name = frame.f_globals.get("__name__")
            if (
                isinstance(module_name, str)
                and module_name.split(".", maxsplit=1)[0]
                not in _SKIPPED_MODULE_ROOTS
            ):
                # nonebot 的实现会沿父模块名逐级向上找，子模块调用同样能命中
                plugin = get_plugin_by_module_name(module_name)
                if plugin is not None and plugin.id_ not in _SKIPPED_MODULE_ROOTS:
                    return plugin
            frame = frame.f_back
    finally:
        del frame

    raise RuntimeError(
        "Cannot detect caller plugin; pass `owner_name` explicitly, "
        "e.g. when calling from a detached task"
    )


def replace_env_vars(
    data: BMODEL_T,
) -> BMODEL_T:
    """递归替换环境变量占位符，但不修改原始数据"""
    data_copy = copy.deepcopy(data)  # 创建原始数据的深拷贝[4,5](@ref)
    if isinstance(data_copy, dict):
        for key, value in data_copy.items():
            data_copy[key] = replace_env_vars(value)
    elif isinstance(data_copy, list):
        for i in range(len(data_copy)):
            data_copy[i] = replace_env_vars(data_copy[i])
    elif isinstance(data_copy, str):
        patterns = (
            r"\$\{(\w+)\}",
            r"\{\{(\w+)\}\}",
        )  # 支持两种格式的占位符，分别为 ${} 和 {{}}

        def replacer(match: re.Match[str]) -> str:
            var_name = match.group(1)
            return os.getenv(var_name, "")  # 若未设置环境变量，返回空字符串

        for pattern in patterns:
            if re.search(pattern, data_copy):
                # 如果匹配到占位符，则进行替换
                data_copy = re.sub(pattern, replacer, data_copy)
                break  # 替换后跳出循环，避免重复替换
    return data_copy


def _raw_annotations(cls: type) -> dict[str, Any]:
    """读取类自身的注解，且不求值。

    Python 3.14 起注解默认延迟求值，``inspect.get_annotations`` 会直接求值，
    一个无关的悬空注解就能在读取阶段抛错；这里用 FORWARDREF 格式只取原始形式。
    """
    if sys.version_info >= (3, 14):
        annotationlib = importlib.import_module("annotationlib")
        return annotationlib.get_annotations(
            cls, format=annotationlib.Format.FORWARDREF
        )
    return cls.__dict__.get("__annotations__", {})  # noqa: RUF063


def _resolve_config_annotation(owner: type, annotation: Any) -> Any:
    """只解析 ``config`` 这一条注解，命名空间取自声明它的类。

    对整个类调用 ``get_type_hints`` 会连带求值 MRO 上的所有注解，无关基类里
    一个无法解析的前向引用就会让初始化失败，因此这里用一个临时类只求值目标
    注解。
    """
    module = sys.modules.get(owner.__module__)
    probe = type(
        "_ConfigAnnotationProbe",
        (),
        {"__annotations__": {"value": annotation}},
    )
    return get_type_hints(
        probe,
        globalns=vars(module) if module else {},
        localns=dict(vars(owner)),
    )["value"]


@dataclass(frozen=True)
class _WatchEntry:
    """单条文件监控注册项"""

    plugin_name: str
    path: Path
    filter: FILTER_TYPE
    callbacks: tuple[CALLBACK_TYPE, ...]


class BaseDataManager(ABC, Generic[T]):
    """
    配置数据管理器基类，实现基于类型注解的自动配置类推导

    该类实现了灵活的配置管理机制，开发者只需声明 config 的类型注解或 config_class = MyConfig
    中的任意一个，系统将自动推导另一个，实现类型安全的配置管理。

    使用方式：
    - 方式1：class MyDataManager(BaseDataManager[MyConfig]): config: MyConfig
    - 方式2：class MyDataManager(BaseDataManager[MyConfig]): config_class = MyConfig
    """

    config: T  # 配置实例，延迟初始化
    config_class: type[T]  # 配置类类型，用于创建配置实例
    _task: asyncio.Task | None = None  # 配置加载任务
    _owner_name = None  # 拥有者插件名称
    _inited: bool = False  # 是否已初始化
    _instance = None  # 单例实例
    __lateinit__: bool = (
        False  # 适用于DataManager需要暴露的情况使用，那么此时需要使用safe_get_config.
    )

    def __new__(cls, *args, **kwargs):
        """实现单例模式，确保每个配置类只有一个实例"""
        if cls._instance is None:
            explicit_owner = cls._owner_name
            # 先完成 owner 推断再落单例，推断失败时不会留下半初始化的实例
            owner_name = explicit_owner or _get_caller_plugin().name
            instance = super().__new__(cls)
            cls._owner_name = owner_name
            cls._instance = instance
            try:
                cls.__init_classvars__()
                if not cls.__lateinit__:
                    instance._init()
            except BaseException:
                if cls._instance is instance:
                    cls._instance = None
                cls._owner_name = explicit_owner
                raise
        return cls._instance

    @classmethod
    def __init_classvars__(cls):
        """
        初始化类变量的方法

        该方法用于在子类中进行类级别的变量初始化。
        在 BaseDataManager 的 __new__ 方法中被调用，允许子类在实例创建前
        执行必要的类变量设置和初始化操作。
        子类可以根据需要重写此方法来实现特定的类级别初始化逻辑。

        Args:
            cls: 当前类对象

        Returns:
            None: 该方法不返回任何值，用于初始化类变量
        """
        ...

    async def __apost_init__(self):
        """
        异步初始化后置处理方法

        该方法用于在实例创建后执行异步初始化操作。
        子类可以根据需要重写此方法来实现特定的异步初始化逻辑，
        例如异步加载配置、初始化网络连接等操作。
        此方法通常在配置管理器完全构造后被调用。

        Args:
            self: 当前实例对象

        Returns:
            None: 该方法不返回任何值，用于执行异步初始化任务
        """
        ...

    @property
    def owner_name(self) -> str:
        """
        获取配置管理器的拥有者名称。

        Returns:
            str: 配置管理器的拥有者名称
        """
        assert self._owner_name is not None
        return self._owner_name

    async def safe_get_config(self) -> T:
        """安全获取配置，等待配置加载完成"""
        if not self._task:
            self._init()
        task = self._task
        assert task
        # 等待方被取消时不要连带取消共享的初始化任务
        await asyncio.shield(task)
        return self.config

    async def refresh_config(self):
        self.config = await UniConfigManager().get_config(self._owner_name)

    @classmethod
    def _infer_config_class(cls) -> type[T]:
        """从 MRO 上的 ``config`` 注解推导配置类。

        注解声明在类上，实例自身没有 ``__annotations__``，所以不能用实例去
        调用 ``get_type_hints``（Python 3.15 起会直接抛 TypeError）。这里按
        MRO 找到第一条 ``config`` 注解，并只解析它。
        """
        for base in cls.__mro__:
            try:
                annotations = _raw_annotations(base)
            except Exception as e:
                # 无关注解在读取阶段炸掉时跳过这个类，别拖累 config 推导
                logger.debug(f"skip annotations of {base.__qualname__}: {e}")
                continue
            if "config" not in annotations:
                continue
            hint = _resolve_config_annotation(base, annotations["config"])
            if isinstance(hint, type):
                return hint
        raise AttributeError("`config_class` and type of config is not defined")

    def _init(self):
        async def callback(owner_name: str, path: Path):
            """
            配置重载回调函数

            Args:
                owner_name (str): 拥有者名称
                path (Path): 配置文件路径
            """
            self.config = await UniConfigManager().get_config_by_class(
                self.config_class
            )
            logger.debug(f"{owner_name} config reloaded")

        async def init():
            """初始化函数"""
            await UniConfigManager().add_config(
                self.config_class, owner_name=self._owner_name, on_reload=callback
            )
            await self.__apost_init__()

        if not self._inited:
            # 如果 config_class 尚未设置，则从类型注解中推导
            if not getattr(self, "config_class", None):
                self.config_class = self._infer_config_class()

            # 创建配置加载任务
            self._task = asyncio.create_task(init())
            self._task.add_done_callback(self._on_init_task_done)

            self._inited = True

    def _on_init_task_done(self, task: Task) -> None:
        """初始化任务失败或被取消时复位，允许重新初始化"""
        if task.cancelled() or task.exception() is not None:
            self._inited = False
            self._task = None


class EnvfulConfigManager(BaseDataManager[T], Generic[T]):
    config: T  # config属性实际上只是个占位符了,它是替换了环境变量的config
    ins_config: T  # 实际配置实例
    _cached_env_config: T | None = None
    _conf_id: int = -1

    def _update_cache(self, value: T | None = None):
        value = value or self.ins_config
        result = replace_env_vars(value.model_dump())
        self._cached_env_config = self.config_class.model_validate(result)
        self._conf_id = hash(pickle.dumps(value))

    def __getattribute__(self, name: str) -> Any:
        if name == "config":
            if self._cached_env_config is None:
                self._update_cache()
            return self._cached_env_config

        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "config":
            if not isinstance(value, self.config_class):
                raise TypeError(
                    f"{self.__class__.__name__} config must be {self.config_class.__name__}"
                )
            if hash(pickle.dumps(value)) != self._conf_id:
                self.ins_config = value
            self._update_cache(value)
        else:
            return super().__setattr__(name, value)


class UniConfigManager(Generic[T]):
    """
    为Amrita/NoneBot插件设计的统一配置管理器

    提供配置文件管理、热重载、文件监控等功能，支持插件的配置管理需求。
    使用单例模式确保全局唯一实例。
    """

    _instance = None
    _lock: defaultdict[str, Lock]
    _callback_lock: defaultdict[str, Lock]
    _file_callback_map: dict[Path, CALLBACK_TYPE]
    _config_classes: dict[str, type[T]]
    _config_classes_id_to_config: dict[
        int, tuple[str, type[T]]
    ]  # id(class) -> (owner_name, class)
    _config_other_files: dict[str, set[Path]]
    _config_directories: dict[str, set[Path]]
    _config_file_cache: dict[str, StringIO]  # Path -> StringIO
    _config_instances: dict[str, T]
    _watch_entries: list[_WatchEntry]
    _watcher_task: Task[Any] | None
    _watch_dirty: asyncio.Event
    _watch_stop: asyncio.Event | None

    def __new__(cls, *args: Any, **kwargs: Any):
        """
        实现单例模式，确保UniConfigManager全局唯一

        Returns:
            UniConfigManager: 类实例
        """
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._config_classes = {}
            cls._config_other_files = defaultdict(set)
            cls._config_instances = {}
            cls._config_directories = defaultdict(set)
            cls._lock = defaultdict(Lock)
            cls._callback_lock = defaultdict(Lock)
            cls._config_file_cache = {}
            cls._config_classes_id_to_config = {}
            cls._watch_entries = []
            cls._watcher_task = None
            cls._watch_dirty = asyncio.Event()
            cls._watch_stop = None
        return cls._instance

    def __del__(self):
        """
        析构函数，清理任务资源
        """
        self._clean_tasks()

    async def add_config(
        self,
        config_class: type[T],
        init_now: bool = True,
        watch: bool = True,
        owner_name: str | None = None,
        on_reload: CALLBACK_TYPE | None = None,
    ):
        """
        添加配置类

        Args:
            config_class (type[T]): 配置类
            init_now (bool, optional): 是否立即初始化. 默认为True
            watch (bool, optional): 是否监控配置文件变更. 默认为True
            owner_name (str | None, optional): 拥有者名称. 默认为None
            on_reload (CALLBACK_TYPE | None, optional): 重载回调函数. 默认为None
        """
        owner_name = owner_name or _get_caller_plugin().name
        logger.debug(f"`{owner_name}` add config `{config_class.__name__}`")
        config_dir = get_config_dir(owner_name)
        registered = False
        try:
            async with self._lock[owner_name]:
                if owner_name in self._config_classes:
                    raise ValueError(
                        f"`{owner_name}` has already registered a config class"
                    )
                self._config_classes[owner_name] = config_class
                # 同一个类被多个 owner 注册时保留最早的条目，避免回滚互相覆盖
                self._config_classes_id_to_config.setdefault(
                    id(config_class), (owner_name, config_class)
                )
                registered = True
                await self._init_config_or_nothing(owner_name, config_dir)

            if init_now:
                self._config_instances[owner_name] = await self.get_config(owner_name)
                await self.save_config(owner_name)

            if watch:
                callbacks: list[CALLBACK_TYPE] = [
                    self._config_reload_callback,
                    *((on_reload,) if on_reload else ()),
                ]
                await self._add_watch_path(
                    owner_name,
                    config_dir / "config.toml",
                    lambda change: Path(change[1]).name == "config.toml",
                    *callbacks,
                )
            if on_reload:
                await on_reload(owner_name, config_dir / "config.toml")
        except BaseException:
            if registered:
                self._rollback_registration(owner_name, config_class)
            raise

    def _rollback_registration(
        self, owner_name: str, config_class: type[T]
    ) -> None:
        """撤销一次没有完成的注册，让调用方可以重试"""
        if self._config_classes.get(owner_name) is config_class:
            self._config_classes.pop(owner_name, None)
        class_id = id(config_class)
        if self._config_classes_id_to_config.get(class_id) == (
            owner_name,
            config_class,
        ):
            self._config_classes_id_to_config.pop(class_id, None)
        # 初始化过程中可能已经缓存了实例，重试时不能复用旧对象
        self._config_instances.pop(owner_name, None)
        self._watch_entries[:] = [
            entry for entry in self._watch_entries if entry.plugin_name != owner_name
        ]

    async def get_plugin_files(self, owner_name: str | None = None) -> set[Path]:
        """
        获取插件注册的文件

        Args:
            owner_name (str): 插件名

        Returns:
            set[Path]: 存储的文件

        Raises:
            KeyError: 插件未注册文件
        """
        owner_name = owner_name or _get_caller_plugin().name
        return self._config_other_files[owner_name]

    async def get_cached_file_by_path(
        self, path: Path, owner_name: str | None = None
    ) -> StringIO:
        """
        获取缓存的文件内容

        Args:
            path (Path): 相对文件路径
            owner_name (str | None, optional): 拥有者名称. 默认为None

        Returns:
            StringIO: 文件内容

        Raises:
            KeyError: 文件未注册或缓存未命中
        """
        owner_name = owner_name or _get_caller_plugin().name
        data_path = get_config_dir(owner_name) / path
        return self._config_file_cache[str(data_path)]

    async def add_file(
        self, name: str, data: str, watch=True, owner_name: str | None = None
    ):
        """
        添加文件

        Args:
            name (str): 文件名
            data (str): 文件内容
            watch (bool, optional): 是否监控文件变更. 默认为True
            owner_name (str | None, optional): 拥有者名称. 默认为None
        """
        owner_name = owner_name or _get_caller_plugin().name
        config_dir = get_config_dir(owner_name)
        file_path = (config_dir / name).resolve()
        logger.info(f"`{owner_name}` added a file named `{name}`")
        if not file_path.exists():
            async with aiofiles.open(file_path, mode="w", encoding="utf-8") as f:
                await f.write(data)
            async with self._lock[owner_name]:
                self._config_other_files[owner_name].add(file_path)
                str_io = StringIO()
                str_io.write(data)
                self._config_file_cache[str(file_path)] = str_io
        if watch:
            await self._add_watch_path(
                owner_name,
                file_path,
                lambda change: Path(change[1]).name == name,
                self._file_reload_callback,
            )

    async def add_directory(
        self,
        name: str,
        callback: CALLBACK_TYPE,
        filter: FILTER_TYPE | None = None,
        watch=True,
        owner_name: str | None = None,
    ):
        """
        添加目录监视

        Args:
            name (str): 目录名
            callback (CALLBACK_TYPE): 回调函数
            filter (FILTER_TYPE | None, optional): 过滤函数. 默认为None
            watch (bool, optional): 是否监控目录变更. 默认为True
            owner_name (str | None, optional): 拥有者名称. 默认为None
        """
        owner_name = owner_name or _get_caller_plugin().name
        config_dir = get_config_dir(owner_name)
        target_path = config_dir / name
        logger.debug(f"`{owner_name}` added a directory: `{name}`")
        if not target_path.exists():
            target_path.mkdir(parents=True, exist_ok=True)
        async with self._lock[owner_name]:
            self._config_directories[owner_name].add(target_path)
        if watch:

            def default_filter(change: watchfiles.main.FileChange):
                """
                默认过滤函数

                Args:
                    change (watchfiles.main.FileChange): 文件变更信息

                Returns:
                    bool: 是否通过过滤
                """
                changed = Path(change[1])
                try:
                    if not changed.is_relative_to(target_path):
                        return False
                except ValueError:
                    return False

                return int(change[0]) in (
                    watchfiles.Change.modified.value,
                    watchfiles.Change.added.value,
                    watchfiles.Change.deleted.value,
                )

            final_filter = filter or default_filter

            await self._add_watch_path(
                owner_name,
                target_path,
                final_filter,
                callback,
            )

    async def get_config_by_class(self, config_class: type[T]) -> T:
        """
        根据配置类获取配置实例

        Args:
            config_class (type[T]): 配置类泛型

        Returns:
            T: 配置实例
        """
        class_id = id(config_class)
        async with self._lock[str(class_id)]:
            owner_name, _ = self._config_classes_id_to_config[class_id]
            async with self._lock[owner_name]:
                config_dir = get_config_dir(owner_name)
                await self._init_config_or_nothing(owner_name, config_dir)
                return self._config_instances[owner_name]

    async def get_config(self, plugin_name: str | None = None) -> T:
        """
        获取配置实例

        Args:
            plugin_name (str | None, optional): 插件名称. 默认为None

        Returns:
            T: 配置实例
        """
        plugin_name = plugin_name or _get_caller_plugin().name
        return self._config_instances.get(
            plugin_name
        ) or await self._get_config_by_file(plugin_name)

    async def get_config_class(self, plugin_name: str | None = None) -> type[T]:
        """
        获取配置类

        Args:
            plugin_name (str | None, optional): 插件名称. 默认为None

        Returns:
            type[T]: 配置类
        """
        return self._config_classes[plugin_name or (_get_caller_plugin().name)]

    async def reload_config(self, owner_name: str | None = None):
        """
        重新加载配置

        Args:
            owner_name (str | None, optional): 拥有者名称. 默认为None
        """
        owner_name = owner_name or _get_caller_plugin().name
        await self._get_config_by_file(owner_name)

    async def loads_config(self, instance: T, owner_name: str | None = None):
        """
        加载配置实例

        Args:
            instance (T): 配置实例
            owner_name (str | None, optional): 拥有者名称. 默认为None
        """
        owner_name = owner_name or _get_caller_plugin().name
        async with self._lock[owner_name]:
            self._config_instances[owner_name] = instance

    async def save_config(self, owner_name: str | None = None):
        """
        保存配置

        Args:
            owner_name (str | None, optional): 拥有者名称. 默认为None
        """
        owner_name = owner_name or _get_caller_plugin().name
        config_dir = get_config_dir(owner_name)
        async with self._lock[owner_name]:
            async with aiofiles.open(
                config_dir / "config.toml", mode="w", encoding="utf-8"
            ) as f:
                await f.write(
                    tomli_w.dumps(self._config_instances[owner_name].model_dump())
                )

    def get_config_classes(self) -> dict[str, type[T]]:
        """
        获取所有已注册的配置类

        Returns:
            dict[str, type[T]]: 插件名到配置类的映射
        """
        return self._config_classes

    def get_config_instances(self) -> dict[str, T]:
        """
        获取所有配置实例

        Returns:
            dict[str, T]: 插件名到配置实例的映射
        """
        return self._config_instances

    def has_config_class(self, plugin_name: str) -> bool:
        """
        检查是否存在指定插件的配置类

        Args:
            plugin_name (str): 插件名称

        Returns:
            bool: 如果存在配置类则返回True，否则返回False
        """
        return plugin_name in self._config_classes

    def has_config_instance(self, plugin_name: str) -> bool:
        """
        检查是否存在指定插件的配置实例

        Args:
            plugin_name (str): 插件名称

        Returns:
            bool: 如果存在配置实例则返回True，否则返回False
        """
        return plugin_name in self._config_instances

    def get_config_instance(self, plugin_name: str) -> T | None:
        """
        获取指定插件的配置实例

        Args:
            plugin_name (str): 插件名称

        Returns:
            T | None: 配置实例，如果不存在则返回None
        """
        return self._config_instances.get(plugin_name)

    def get_config_instance_not_none(self, plugin_name: str) -> T:
        """
        获取指定插件的配置实例（非空）

        Args:
            plugin_name (str): 插件名称

        Returns:
            T: 配置实例

        Raises:
            KeyError: 如果插件名称不存在
        """
        if plugin_name not in self._config_instances:
            raise KeyError(f"Configuration instance for '{plugin_name}' not found")
        return self._config_instances[plugin_name]

    def get_config_class_by_name(self, plugin_name: str) -> type[T] | None:
        """
        根据插件名称获取配置类

        Args:
            plugin_name (str): 插件名称

        Returns:
            type[T] | None: 配置类，如果不存在则返回None
        """
        return self._config_classes.get(plugin_name)

    async def _get_config_by_file(self, plugin_name: str) -> T:
        """
        从文件获取配置

        Args:
            plugin_name (str): 插件名称

        Returns:
            T: 配置实例
        """
        config_dir = get_config_dir(plugin_name)
        async with self._lock[plugin_name]:
            await self._init_config_or_nothing(plugin_name, config_dir)
            async with aiofiles.open(
                config_dir / "config.toml", encoding="utf-8"
            ) as f:
                config = tomli.loads(await f.read())
                config_class = self._config_classes[plugin_name].model_validate(
                    config
                )
                self._config_instances[plugin_name] = config_class
        return config_class

    async def _init_config_or_nothing(self, plugin_name: str, config_dir: Path):
        """
        初始化配置或什么都不做

        Args:
            plugin_name (str): 插件名称
            config_dir (Path): 配置目录路径
        """
        config_file = config_dir / "config.toml"
        await asyncio.to_thread(config_dir.mkdir, parents=True, exist_ok=True)
        if not config_file.exists() or not config_file.is_file():
            if (config_instance := self._config_instances.get(plugin_name)) is None:
                config_instance = self._config_classes[plugin_name]()
                self._config_instances[plugin_name] = config_instance
            async with aiofiles.open(config_file, mode="w", encoding="utf-8") as f:
                await f.write(tomli_w.dumps(config_instance.model_dump()))

    async def _add_watch_path(
        self,
        plugin_name: str,
        path: Path,
        filter: FILTER_TYPE,
        *callbacks: CALLBACK_TYPE,
    ):
        """
        添加文件监听

        不再为每个路径单独启动监控任务，而是把注册项写入全局注册表，
        由唯一的 watcher 任务统一监控、串行派发。

        注册键为 ``(plugin_name, path)``：同一路径被重复注册时不会追加新条目，
        而是把新的回调并入已有条目，避免一次文件变更触发重复回调。

        Args:
            plugin_name (str): 插件名称
            path (Path): 路径
            filter (FILTER_TYPE): 过滤函数
            *callbacks (CALLBACK_TYPE): 回调函数列表
        """
        target = Path(path)
        for index, existing in enumerate(self._watch_entries):
            if existing.plugin_name == plugin_name and existing.path == target:
                merged = existing.callbacks + tuple(
                    cb for cb in callbacks if cb not in existing.callbacks
                )
                if merged == existing.callbacks:
                    # 已注册且没有新增回调，无需重启 watcher
                    return
                self._watch_entries[index] = _WatchEntry(
                    plugin_name, target, existing.filter, merged
                )
                break
        else:
            self._watch_entries.append(
                _WatchEntry(plugin_name, target, filter, tuple(callbacks))
            )
        self._watch_dirty.set()
        # 已有 watcher 正在运行，通知它带上新的路径集合重启
        if self._watch_stop is not None:
            self._watch_stop.set()
        self._ensure_watcher()

    def _ensure_watcher(self) -> None:
        """确保唯一的 watcher 任务正在运行"""
        if self._watcher_task is None or self._watcher_task.done():
            self._watcher_task = asyncio.create_task(self._watcher_loop())

    def _collect_roots(self) -> tuple[Path, ...]:
        """
        计算交给 watchfiles 的路径集合。

        去重，并丢弃被某个目录根覆盖的子路径，避免同一文件被重复上报。
        """
        roots: list[Path] = []
        for path in sorted(
            {entry.path for entry in self._watch_entries},
            key=lambda item: len(item.parts),
        ):
            if any(
                path != root and path.is_relative_to(root) for root in roots
            ):
                continue
            roots.append(path)
        return tuple(roots)

    @staticmethod
    def _in_scope(changed: Path, watched: Path) -> bool:
        """判断变更路径是否落在某条注册项的监控范围内"""
        if changed == watched:
            return True
        try:
            return changed.is_relative_to(watched)
        except (TypeError, ValueError):
            return False

    async def _watcher_loop(self) -> None:
        """
        唯一的监控循环。

        用一次 watchfiles.awatch 覆盖所有注册路径；注册表变化时通过
        stop_event 退出，并带着新的路径集合重启。
        """
        while True:
            paths = self._collect_roots()
            if not paths:
                await self._watch_dirty.wait()
                self._watch_dirty.clear()
                continue

            stop = asyncio.Event()
            self._watch_stop = stop
            try:
                async for changes in watchfiles.awatch(*paths, stop_event=stop):
                    await self._dispatch(changes)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.opt(exception=e, colors=True).error("Error in watcher loop")
            finally:
                if self._watch_stop is stop:
                    self._watch_stop = None

            if not stop.is_set():
                # awatch 非正常退出，稍作等待避免紧循环
                await asyncio.sleep(1)

    async def _dispatch(
        self, changes: set[tuple[watchfiles.Change, str]]
    ) -> None:
        """把一批文件变更串行派发给匹配的注册项"""
        for change in changes:
            changed = Path(change[1])
            for entry in tuple(self._watch_entries):
                if not self._in_scope(changed, entry.path):
                    continue
                try:
                    matched = entry.filter(change)
                except Exception as e:
                    logger.opt(exception=e, colors=True).error(
                        f"Error in watch filter for {entry.path}"
                    )
                    continue
                if not matched:
                    continue
                try:
                    async with self._callback_lock[entry.plugin_name]:
                        for callback in entry.callbacks:
                            await callback(entry.plugin_name, entry.path)
                except Exception as e:
                    logger.opt(exception=e, colors=True).error(
                        "Error while calling callback function"
                    )

    async def _config_reload_callback(self, plugin_name: str, _) -> None:
        """
        配置重载回调函数

        Args:
            plugin_name (str): 插件名称
            _ : 未使用的参数
        """
        logger.info(f"{plugin_name} 配置文件已修改，正在重载中......")
        await self._get_config_by_file(plugin_name)
        logger.success(f"{plugin_name} 配置文件已重载")

    async def _file_reload_callback(self, plugin_name: str, path: Path) -> None:
        """
        文件重载回调函数

        Args:
            plugin_name (str): 插件名称
            path (Path): 文件路径
        """
        logger.info(f"{plugin_name} ({path.name})文件已修改，正在重载中......")
        async with self._lock[plugin_name]:
            path_str = str(path)
            async with aiofiles.open(path, encoding="utf-8") as f:
                self._config_file_cache[path_str] = StringIO(await f.read())
        logger.success(f"{plugin_name} ({path.name})文件已重载")

    def _clean_tasks(self) -> None:
        """
        清理 watcher 任务
        """
        if self._watcher_task is not None:
            self._watcher_task.cancel()
            self._watcher_task = None
        self._watch_entries.clear()
