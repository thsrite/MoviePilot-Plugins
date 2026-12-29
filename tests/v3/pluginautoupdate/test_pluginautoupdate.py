"""插件更新管理：保留绑定来源并核实运行版本。"""

import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.plugin import catalog
from app.runtime.loop import main_loop_registry
from app.schemas.plugin import Plugin


# V3 通过兼容层加载该 V2 插件。单独加载源码，避免修改宿主插件搜索路径。
SOURCE = Path(__file__).resolve().parents[3] / "plugins.v2/pluginautoupdate/__init__.py"
spec = spec_from_file_location("test_compat_pluginautoupdate", SOURCE)
module = module_from_spec(spec)
spec.loader.exec_module(module)

BOUND = "https://github.com/example/original"
OTHER = "https://github.com/example/fork"


def candidate(repo, version):
    return Plugin(id="Cover", plugin_name=repo.split("/")[-1], installed=True,
                  repo_url=repo, plugin_version=version, has_update=version != "0.9.6")


@pytest.fixture
def updater(monkeypatch):
    local = candidate(BOUND, "0.9.6")
    manager = Mock()
    manager.get_local_plugins.return_value = [local]
    manager.get_local_plugin_version.return_value = "0.9.7"
    helper = Mock()
    helper.install.return_value = (True, "")
    monkeypatch.setattr(module, "PluginManager", lambda: manager)
    monkeypatch.setattr(module, "PluginHelper", lambda: helper)
    monkeypatch.setattr(module, "SystemConfigOper", lambda: Mock(get=lambda _: ["Cover"]))
    monkeypatch.setattr(module, "Scheduler", lambda: Mock(list=lambda: []))
    plugin = module.PluginAutoUpdate()
    plugin._enabled = plugin._update = plugin._notify = True
    plugin.post_message = Mock()

    # V3 市场先合并同 ID 的条目，再从完整候选中恢复绑定仓库的更新。
    identity = SimpleNamespace(normalized_plugin_id="cover", trusted_source_key="github:example/original")
    online = AsyncMock(return_value=[candidate(OTHER, "3.5.0"), candidate(BOUND, "0.9.7")])
    query = catalog.PluginCatalogQuery(
        installed_plugins=lambda: [local], local_plugins=lambda: [local],
        local_repo_plugins=list, online_candidates=online,
        process_plugins=lambda higher, base: higher[:1],
        identities=AsyncMock(return_value=[identity]), free_threaded=lambda: False,
    )
    monkeypatch.setattr(catalog, "get_plugin_catalog_query", lambda: query)
    return plugin, manager, helper, online


def run_update(plugin):
    async def run():
        owner = main_loop_registry.register(asyncio.get_running_loop())
        try:
            await asyncio.to_thread(plugin.plugin_update)
        finally:
            main_loop_registry.release(owner)

    asyncio.run(run())


@pytest.mark.parametrize("bound", [[], [candidate(BOUND, "0.9.6")]])
def test_other_source_does_not_trigger_update(updater, bound):
    plugin, manager, helper, online = updater
    online.return_value = [candidate(OTHER, "3.5.0"), *bound]
    run_update(plugin)
    helper.install.assert_not_called()
    manager.reload_plugin.assert_not_called()
    plugin.post_message.assert_not_called()


def test_bound_update_wins_over_higher_fork(updater):
    plugin, manager, helper, _ = updater
    run_update(plugin)
    helper.install.assert_called_once_with(pid="Cover", repo_url=BOUND)
    manager.reload_plugin.assert_not_called()
    plugin.post_message.assert_called_once()
    assert plugin.post_message.call_args.kwargs["title"] == "插件 original 更新成功"
    assert "v0.9.6 -> v0.9.7" in plugin.post_message.call_args.kwargs["text"]


@pytest.mark.parametrize("actual", ["0.9.6", "0.9.8", None])
def test_install_success_requires_matching_runtime_version(updater, actual):
    plugin, manager, helper, _ = updater
    manager.get_local_plugin_version.return_value = actual
    run_update(plugin)
    helper.install.assert_called_once()
    plugin.post_message.assert_not_called()


def test_query_failure_does_not_fall_back_to_merged_catalog(updater):
    plugin, manager, helper, online = updater
    online.side_effect = RuntimeError("market unavailable")
    run_update(plugin)
    manager.get_online_plugins.assert_not_called()
    helper.install.assert_not_called()
    plugin.post_message.assert_not_called()


def test_v2_reloads_before_reading_local_version(updater):
    plugin, manager, helper, _ = updater
    del manager.async_get_online_plugin_candidates
    manager.get_online_plugins.return_value = [candidate(BOUND, "0.9.9"), candidate(BOUND, "0.9.10")]
    manager.reload_plugin.side_effect = lambda _: setattr(
        manager.get_local_plugins.return_value[0], "plugin_version", "0.9.10"
    )
    plugin.plugin_update()
    helper.install.assert_called_once()
    manager.reload_plugin.assert_called_once_with("Cover")
    plugin.post_message.assert_called_once()
    assert "v0.9.6 -> v0.9.10" in plugin.post_message.call_args.kwargs["text"]


def test_notifications_only_use_bound_source(updater):
    plugin, _, helper, _ = updater
    plugin._update = False
    run_update(plugin)
    helper.install.assert_not_called()
    plugin.post_message.assert_called_once()
    assert plugin.post_message.call_args.kwargs["title"] == "插件 original 有更新啦"


def test_unbound_source_is_skipped(updater):
    plugin, _, helper, _ = updater
    catalog.get_plugin_catalog_query()._identities.return_value = []
    run_update(plugin)
    helper.install.assert_not_called()
    plugin.post_message.assert_not_called()
