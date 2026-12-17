import os
import shutil
import sys
import textwrap

import nonebot
import pytest
from nonebot import require
from nonebug import App  # type:ignore
from pydantic import BaseModel


class TestConfig(BaseModel):
    option1: str = "default_value"
    option2: int = 42
    enabled: bool = True


class TestConfigWithEnv(TestConfig):
    option1: str = "${UNICONF_OPTION1}"


@pytest.mark.asyncio
async def test_integration_full_config_env(app: App):
    """测试完整的配置生命周期(带有环境变量支持)"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import EnvfulConfigManager, UniConfigManager

    owner_name = "test_plugin2"
    conf_dir = get_config_dir(owner_name)
    shutil.rmtree(conf_dir, ignore_errors=True)
    os.mkdir(conf_dir)
    default_config = TestConfig()
    os.environ["UNICONF_OPTION1"] = "default_value"

    class TestDataManager(EnvfulConfigManager[TestConfigWithEnv]):
        config: TestConfigWithEnv
        _owner_name = owner_name

    # 重置单例
    UniConfigManager._instance = None

    # 创建数据管理器
    manager = TestDataManager()

    # 获取初始配置
    config = await manager.safe_get_config()
    assert isinstance(config, TestConfig)
    assert config.option1 == default_config.option1
    assert config.option2 == default_config.option2

    # 修改配置
    # config.option1 = "updated_value"
    # config.option2 = 123
    # 修改被替换环境变量占位符的变量并不会更改原始的配置实例，因此实际开发如果确实需要修改实例则应访问`ins_config`属性。


@pytest.mark.asyncio
async def test_integration_full_config_lifecycle(app: App):
    """测试完整的配置生命周期"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import BaseDataManager, UniConfigManager

    owner_name = "test_plugin"
    conf_dir = get_config_dir(owner_name)
    shutil.rmtree(conf_dir, ignore_errors=True)
    os.mkdir(conf_dir)
    default_config = TestConfig()

    class TestDataManager(BaseDataManager[TestConfig]):
        config: TestConfig
        _owner_name = owner_name

    # 重置单例
    UniConfigManager._instance = None
    BaseDataManager._instance = None

    # 创建数据管理器
    manager = TestDataManager()
    uni_manager = UniConfigManager()

    # 获取初始配置
    config = await manager.safe_get_config()
    assert isinstance(config, TestConfig)
    assert config.option1 == default_config.option1
    assert config.option2 == default_config.option2

    # 修改配置
    config.option1 = "updated_value"
    config.option2 = 123

    # 通过UniConfigManager获取同一配置，验证是否更新

    same_config: TestConfig = await uni_manager.get_config(owner_name)
    assert same_config.option1 == "updated_value"
    assert same_config.option2 == 123

    # 保存配置
    await uni_manager.save_config(owner_name)

    # 重新加载配置
    await uni_manager.reload_config(owner_name)
    reloaded_config = await uni_manager.get_config(owner_name)

    # 验证重载后的值
    assert reloaded_config.option1 == "updated_value"
    assert reloaded_config.option2 == 123


@pytest.mark.asyncio
async def test_explicit_config_class_skips_instance_annotations(app: App):
    """显式声明 config_class 时不应再读取实例注解(Python 3.15 回归)"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import BaseDataManager, UniConfigManager

    owner_name = "test_plugin_explicit"
    conf_dir = get_config_dir(owner_name)
    shutil.rmtree(conf_dir, ignore_errors=True)
    os.mkdir(conf_dir)

    class ExplicitDataManager(BaseDataManager[TestConfig]):
        # 只设置 config_class，不声明 config 注解；
        # 这条解析不了的无关注解也不应被求值
        config_class = TestConfig
        broken: "DefinitelyNotDefined"  # type: ignore  # noqa: F821
        _owner_name = owner_name

    UniConfigManager._instance = None
    ExplicitDataManager._instance = None

    manager = ExplicitDataManager()
    config = await manager.safe_get_config()
    assert isinstance(config, TestConfig)
    assert config.option2 == 42


@pytest.mark.asyncio
async def test_forward_ref_config_annotation(app: App):
    """config 使用前向引用字符串时仍能从类注解推导 config_class"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import BaseDataManager, UniConfigManager

    owner_name = "test_plugin_forward_ref"
    conf_dir = get_config_dir(owner_name)
    shutil.rmtree(conf_dir, ignore_errors=True)
    os.mkdir(conf_dir)

    class ForwardRefDataManager(BaseDataManager):
        config: "TestConfig"
        _owner_name = owner_name

    UniConfigManager._instance = None
    ForwardRefDataManager._instance = None

    manager = ForwardRefDataManager()
    config = await manager.safe_get_config()
    assert isinstance(config, TestConfig)
    assert config.enabled is True


@pytest.mark.asyncio
async def test_unrelated_base_annotations_do_not_break_inference(app: App):
    """推导 config 时不应求值其它基类上无法解析的注解"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import BaseDataManager, UniConfigManager

    owner_name = "test_plugin_broken_base"
    conf_dir = get_config_dir(owner_name)
    shutil.rmtree(conf_dir, ignore_errors=True)
    os.mkdir(conf_dir)

    class BrokenMixin:
        broken: "DefinitelyNotDefined"  # type: ignore  # noqa: F821

    class DeclaresConfig:
        config: TestConfig

    class MixedDataManager(BrokenMixin, DeclaresConfig, BaseDataManager[TestConfig]):
        _owner_name = owner_name

    UniConfigManager._instance = None
    MixedDataManager._instance = None

    manager = MixedDataManager()
    config = await manager.safe_get_config()
    assert isinstance(config, TestConfig)


@pytest.mark.asyncio
async def test_forward_ref_object_config_annotation(app: App):
    """config 直接使用 ForwardRef 对象时也应能解析"""
    from typing import ForwardRef

    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import BaseDataManager, UniConfigManager

    owner_name = "test_plugin_forward_ref_object"
    conf_dir = get_config_dir(owner_name)
    shutil.rmtree(conf_dir, ignore_errors=True)
    os.mkdir(conf_dir)

    class ForwardRefObjectManager(BaseDataManager):
        config: ForwardRef("TestConfig")  # type: ignore
        _owner_name = owner_name

    UniConfigManager._instance = None
    ForwardRefObjectManager._instance = None

    manager = ForwardRefObjectManager()
    config = await manager.safe_get_config()
    assert isinstance(config, TestConfig)


@pytest.mark.asyncio
async def test_add_config_rolls_back_on_cancel(app: App, monkeypatch):
    """初始化被取消时应回滚注册，允许之后重试"""
    import asyncio

    require("nonebot_plugin_localstore")
    from nonebot_plugin_uniconf import UniConfigManager

    owner_name = "test_plugin_cancel_rollback"
    UniConfigManager._instance = None
    uni_manager = UniConfigManager()

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(uni_manager, "_init_config_or_nothing", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await uni_manager.add_config(TestConfig, owner_name=owner_name)

    assert not uni_manager.has_config_class(owner_name)


@pytest.mark.asyncio
async def test_add_config_rolls_back_on_late_failure(app: App, monkeypatch):
    """注册后的后续步骤失败时也要回滚，允许重试"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import UniConfigManager

    owner_name = "test_plugin_late_failure"
    conf_dir = get_config_dir(owner_name)
    shutil.rmtree(conf_dir, ignore_errors=True)
    os.mkdir(conf_dir)

    UniConfigManager._instance = None
    uni_manager = UniConfigManager()

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(uni_manager, "save_config", boom)
    with pytest.raises(RuntimeError):
        await uni_manager.add_config(TestConfig, owner_name=owner_name)

    assert not uni_manager.has_config_class(owner_name)
    assert owner_name not in uni_manager.get_config_instances()

    monkeypatch.delattr(uni_manager, "save_config")
    await uni_manager.add_config(TestConfig, owner_name=owner_name)
    assert uni_manager.has_config_class(owner_name)


@pytest.mark.asyncio
async def test_failed_registration_keeps_other_owner_mapping(app: App, monkeypatch):
    """同一个配置类被多个 owner 注册时，失败回滚不应删掉别人的映射"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    from nonebot_plugin_uniconf import UniConfigManager

    owner_ok = "test_plugin_shared_ok"
    owner_bad = "test_plugin_shared_bad"
    for owner in (owner_ok, owner_bad):
        conf_dir = get_config_dir(owner)
        shutil.rmtree(conf_dir, ignore_errors=True)
        os.mkdir(conf_dir)

    UniConfigManager._instance = None
    uni_manager = UniConfigManager()
    await uni_manager.add_config(TestConfig, owner_name=owner_ok, watch=False)

    original = uni_manager._init_config_or_nothing

    async def selective(plugin_name, config_dir):
        if plugin_name == owner_bad:
            raise RuntimeError("boom")
        await original(plugin_name, config_dir)

    monkeypatch.setattr(uni_manager, "_init_config_or_nothing", selective)

    with pytest.raises(RuntimeError):
        await uni_manager.add_config(TestConfig, owner_name=owner_bad, watch=False)

    assert not uni_manager.has_config_class(owner_bad)
    assert isinstance(await uni_manager.get_config_by_class(TestConfig), TestConfig)


@pytest.mark.asyncio
async def test_owner_inferred_from_caller_plugin(app: App, tmp_path, monkeypatch):
    """不传 owner_name 时，owner 应为调用方插件而不是 uniconf 自身"""
    require("nonebot_plugin_localstore")
    from nonebot_plugin_localstore import get_config_dir

    module_name = "uniconf_infer_probe"
    package = tmp_path / module_name
    package.mkdir()
    package.joinpath("__init__.py").write_text(
        textwrap.dedent(
            """
            from nonebot import require

            require("nonebot_plugin_localstore")

            from pydantic import BaseModel

            from nonebot_plugin_uniconf import BaseDataManager, UniConfigManager


            class ProbeConfig(BaseModel):
                value: int = 1


            class ProbeManager(BaseDataManager[ProbeConfig]):
                __lateinit__ = True
                config: ProbeConfig


            manager = ProbeManager()
            uni_manager = UniConfigManager()


            async def register(config_class, **kwargs):
                return await uni_manager.add_config(config_class, **kwargs)
            """
        )
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    shutil.rmtree(get_config_dir(module_name), ignore_errors=True)

    plugin = nonebot.load_plugin(module_name)
    assert plugin is not None
    module = sys.modules[module_name]

    assert module.manager.owner_name == plugin.name
    assert module.manager.owner_name != "nonebot_plugin_uniconf"

    class ExtraConfig(BaseModel):
        value: int = 2

    await module.register(ExtraConfig, watch=False)
    assert module.uni_manager.has_config_class(plugin.name)
    assert not module.uni_manager.has_config_class("nonebot_plugin_uniconf")

    shutil.rmtree(get_config_dir(plugin.name), ignore_errors=True)


@pytest.mark.asyncio
async def test_failed_owner_inference_does_not_poison_singleton(app: App):
    """推断失败时不应留下半初始化的单例，再次构造仍会重新推断"""
    from nonebot_plugin_uniconf import BaseDataManager

    class UnnamedManager(BaseDataManager[TestConfig]):
        __lateinit__ = True
        config: TestConfig

    UnnamedManager._instance = None

    with pytest.raises(RuntimeError):
        UnnamedManager()

    assert UnnamedManager._instance is None
    assert UnnamedManager._owner_name is None
