"""T2IConfig 的归一化行为：WebUI 传字符串、字段缺失、非法端口都要稳妥。"""

from t2i_plugin.config import (
    DEFAULT_DOWNLOAD_HOST,
    DEFAULT_FALLBACK_ENDPOINT,
    DEFAULT_PORT,
    T2IConfig,
)


def test_defaults_match_upstream_port():
    config = T2IConfig.from_raw({})
    assert config.server.enabled is True
    assert config.server.port == DEFAULT_PORT == 8999
    assert config.server.fallback_endpoint == DEFAULT_FALLBACK_ENDPOINT
    assert config.browser.download_host == DEFAULT_DOWNLOAD_HOST
    assert config.endpoint.auto_configure is False
    # 默认启用 no_sandbox：AstrBot 官方镜像以 root 运行，Chromium 需要 --no-sandbox
    assert config.render.no_sandbox is True


def test_string_values_from_webui_are_coerced():
    config = T2IConfig.from_raw(
        {
            "server": {
                "enabled": "false",
                "port": "6200",
                "host": "  0.0.0.0  ",
                "auth_token": " tok ",
            },
            "render": {"concurrency": "0", "no_sandbox": "yes", "default_quality": "77"},
            "browser": {"cleanup_orphans": "off"},
            "storage": {"image_lifetime_hours": "1"},
        }
    )
    assert config.server.enabled is False
    assert config.server.port == 6200
    assert config.server.host == "0.0.0.0"
    assert config.server.auth_token == "tok"
    # 并发至少为 1，质量与保留时长原样透传
    assert config.render.concurrency == 1
    assert config.render.no_sandbox is True
    assert config.render.default_quality == 77
    assert config.browser.cleanup_orphans is False
    assert config.storage.image_lifetime_hours == 1


def test_invalid_values_fall_back_to_defaults():
    config = T2IConfig.from_raw(
        {
            "server": {"port": 70000},
            "render": {"concurrency": "abc"},
            "browser": {"install_timeout_seconds": 1},
            "storage": {"cleanup_interval_minutes": 0},
        }
    )
    assert config.server.port == DEFAULT_PORT
    assert config.render.concurrency == 2
    assert config.browser.install_timeout_seconds == 60
    assert config.storage.cleanup_interval_minutes == 5


def test_non_dict_sections_are_ignored():
    config = T2IConfig.from_raw({"server": "oops", "render": None})
    assert config.server.port == DEFAULT_PORT
    assert config.render.concurrency == 2


def test_resolve_service_url_prefers_explicit_override_and_normalizes_wildcard():
    config = T2IConfig.from_raw({})
    config.server.host = "0.0.0.0"
    assert config.resolve_service_url() == "http://127.0.0.1:8999/text2img"

    config.endpoint.service_url = "http://plugin.local:1234/text2img"
    assert config.resolve_service_url() == "http://plugin.local:1234/text2img"


def test_output_defaults_follow_astrbot():
    config = T2IConfig.from_raw({})
    assert config.output.enabled is False
    assert config.output.word_threshold == 150
    assert config.output.copy_extra == "merged"
    assert config.output.core_synced is False


def test_output_values_are_normalized():
    config = T2IConfig.from_raw(
        {
            "output": {
                "enabled": "true",
                "word_threshold": "20",
                "copy_extra": "separate",
                "core_synced": "yes",
            }
        }
    )
    assert config.output.enabled is True
    assert config.output.word_threshold == 50  # AstrBot 的最小值
    assert config.output.copy_extra == "separate"
    assert config.output.core_synced is True


def test_copy_extra_modes_are_accepted():
    # merged = QQ 合并转发；single = 一条普通文本；separate = 每项单独一条
    for mode in ("merged", "single", "separate", "off"):
        config = T2IConfig.from_raw({"output": {"copy_extra": mode}})
        assert config.output.copy_extra == mode


def test_unknown_copy_extra_mode_falls_back_to_merged():
    config = T2IConfig.from_raw({"output": {"copy_extra": "bogus"}})
    assert config.output.copy_extra == "merged"


def test_copy_kinds_default_to_everything():
    config = T2IConfig.from_raw({})
    assert config.output.copy_kinds == ("links", "code", "config", "paths")


def test_copy_kinds_are_filtered_and_put_in_fixed_order():
    config = T2IConfig.from_raw(
        {"output": {"copy_kinds": ["paths", "links", "bogus", "links"]}}
    )
    assert config.output.copy_kinds == ("links", "paths")


def test_empty_copy_kinds_means_nothing_to_send():
    config = T2IConfig.from_raw({"output": {"copy_kinds": []}})
    assert config.output.copy_kinds == ()


def test_output_threshold_falls_back_on_garbage():
    config = T2IConfig.from_raw({"output": {"word_threshold": "abc"}})
    assert config.output.word_threshold == 150


def test_removed_endpoint_enable_t2i_output_is_ignored():
    # 总开关改由 output.enabled 统一管理，旧字段不再参与解析
    config = T2IConfig.from_raw({"endpoint": {"enable_t2i_output": True}})
    assert not hasattr(config.endpoint, "enable_t2i_output")


def test_device_scale_factor_defaults_and_coercion():
    """输出清晰度：默认 2 倍，WebUI 字符串可用，越界与非法值要稳妥收敛。"""
    assert T2IConfig.from_raw({}).render.device_scale_factor == 2.0
    assert (
        T2IConfig.from_raw({"render": {"device_scale_factor": "1.5"}})
        .render.device_scale_factor
        == 1.5
    )
    # 上下限：低于 1 只会更糊，高于 3 只会让图片白涨体积
    assert (
        T2IConfig.from_raw({"render": {"device_scale_factor": 9}})
        .render.device_scale_factor
        == 3.0
    )
    assert (
        T2IConfig.from_raw({"render": {"device_scale_factor": "0.2"}})
        .render.device_scale_factor
        == 1.0
    )
    assert (
        T2IConfig.from_raw({"render": {"device_scale_factor": "abc"}})
        .render.device_scale_factor
        == 2.0
    )


def test_external_device_scale_factor_defaults_to_one():
    """外部调用（第三方插件直连）默认 1 倍：它们按 CSS 像素拼版，2 倍会被裁。"""
    assert T2IConfig.from_raw({}).render.external_device_scale_factor == 1.0
    # 非法值回落到 1.0，而不是 AstrBot 那一路的 2.0
    assert (
        T2IConfig.from_raw({"render": {"external_device_scale_factor": "abc"}})
        .render.external_device_scale_factor
        == 1.0
    )
    assert (
        T2IConfig.from_raw({"render": {"external_device_scale_factor": "2.5"}})
        .render.external_device_scale_factor
        == 2.5
    )
    assert (
        T2IConfig.from_raw({"render": {"external_device_scale_factor": 9}})
        .render.external_device_scale_factor
        == 3.0
    )


def test_quality_floor_is_bounded_and_defaults_to_70():
    assert T2IConfig.from_raw({}).render.quality_floor == 70
    assert T2IConfig.from_raw({"render": {"quality_floor": "0"}}).render.quality_floor == 0
    assert T2IConfig.from_raw({"render": {"quality_floor": 200}}).render.quality_floor == 100
    assert T2IConfig.from_raw({"render": {"quality_floor": -5}}).render.quality_floor == 0
