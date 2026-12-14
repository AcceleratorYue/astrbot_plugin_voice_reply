"""插件包入口：在 AstrBot 构造配置对象之前完成旧配置迁移。

为什么迁移必须放在这里
----------------------
AstrBot 加载插件的顺序是（``star_manager.py``）：

1. ``__import__(... .main)``  ← 触发本文件；
2. ``AstrBotConfig(config_path=..., schema=_conf_schema.json)``；
3. 实例化插件类。

第 2 步的 ``check_config_integrity`` 会拿 schema 当"参考配置"：
**schema 里没有的键一律当作已删除，直接从磁盘配置里丢掉**。
设置界面改成按功能区分组（``object`` 嵌套）后，旧的平铺键（含 API Key、
参考音频路径、自定义提示词）会在这一步被静默清空。

只有在第 1 步、也就是本文件里把磁盘配置改写成嵌套结构，第 2 步才会认为
一切正常。所以迁移放在包导入时执行，并且必须是幂等的。

失败处理
--------
迁移失败绝不能阻断插件加载；但也不能静默：读取/解析失败、非对象、写盘异常、
备份失败、写后校验失败都会打 WARNING。写入后立即回读校验（JSON 可解析且带
``config_layout_version == 2``），校验失败时用迁移前内容自动回滚。
"""

from __future__ import annotations

import json
import os

PLUGIN_NAME = "astrbot_plugin_voice_reply"
MIGRATION_MARK = "config_layout_version"
LAYOUT_VERSION = 2


def _config_path() -> str | None:
    """定位本插件的配置文件路径。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_config_path
    except Exception as exc:  # noqa: BLE001
        _log(f"配置迁移跳过：无法定位配置目录（{type(exc).__name__}: {exc}）", warning=True)
        return None
    try:
        return os.path.join(get_astrbot_config_path(), f"{PLUGIN_NAME}_config.json")
    except Exception as exc:  # noqa: BLE001
        _log(f"配置迁移跳过：拼接配置路径失败（{type(exc).__name__}: {exc}）", warning=True)
        return None


def _validate(path: str) -> bool:
    """写后回读校验：JSON 可解析、根为对象、带当前 layout 标记。"""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except Exception as exc:  # noqa: BLE001
        _log(f"配置迁移校验失败：回读解析异常（{type(exc).__name__}: {exc}）", warning=True)
        return False
    if not isinstance(data, dict):
        _log("配置迁移校验失败：配置根节点不是对象", warning=True)
        return False
    if data.get(MIGRATION_MARK) != LAYOUT_VERSION:
        _log(
            f"配置迁移校验失败：{MIGRATION_MARK}={data.get(MIGRATION_MARK)!r}，"
            f"期望 {LAYOUT_VERSION}",
            warning=True,
        )
        return False
    return True


def _migrate() -> bool:
    """执行迁移。返回是否已完成（已是新结构或迁移成功）。"""
    path = _config_path()
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, encoding="utf-8-sig") as handle:
            raw = handle.read()
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        _log(f"配置迁移跳过：读取/解析配置失败，保留原文件（{type(exc).__name__}: {exc}）", warning=True)
        return False
    if not isinstance(data, dict):
        _log("配置迁移跳过：配置根节点不是对象，保留原文件", warning=True)
        return False
    if data.get(MIGRATION_MARK) == LAYOUT_VERSION:
        return True

    from .config_map import migrate_flat_to_nested

    try:
        nested, moved = migrate_flat_to_nested(data)
    except Exception as exc:  # noqa: BLE001
        _log(f"配置迁移失败：映射旧配置异常，保留原文件（{type(exc).__name__}: {exc}）", warning=True)
        return False

    # 迁移前留一份原样备份，出问题可以手工回滚
    backup = f"{path}.bak_flat_layout"
    if not os.path.exists(backup):
        try:
            with open(backup, "w", encoding="utf-8") as handle:
                handle.write(raw)
        except OSError as exc:
            _log(f"配置迁移警告：写入备份失败（{type(exc).__name__}: {exc}），仍继续迁移", warning=True)

    nested[MIGRATION_MARK] = LAYOUT_VERSION
    try:
        _write(path, nested)
    except Exception as exc:  # noqa: BLE001
        # _write 使用临时文件 + os.replace；失败时原文件应保持不变
        _log(f"配置迁移失败：写入新配置异常，保留原文件（{type(exc).__name__}: {exc}）", warning=True)
        return False

    if not _validate(path):
        _log("配置迁移校验失败：尝试用原内容回滚", warning=True)
        try:
            _restore(path, raw)
            _log("配置迁移已回滚到原内容；本次按旧结构继续运行", warning=True)
        except Exception as exc:  # noqa: BLE001
            _log(f"配置迁移回滚失败，请手工检查 {path}（{type(exc).__name__}: {exc}）", warning=True)
        return False

    if moved:
        _log(f"配置已迁移为分组结构（{len(moved)} 项）")
    else:
        _log("配置无需搬迁平铺键，已写入布局标记")
    return True


def _write(path: str, data: dict) -> None:
    tmp = f"{path}.migrating"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=4)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _restore(path: str, raw: str) -> None:
    """用迁移前的原始文本恢复配置（原子替换）。"""
    tmp = f"{path}.rollback"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(raw)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _log(message: str, *, warning: bool = False) -> None:
    try:
        from astrbot.api import logger

        if warning:
            logger.warning(f"[voice_reply] {message}")
        else:
            logger.info(f"[voice_reply] {message}")
    except Exception:
        pass


try:
    _migrate()
except Exception as exc:  # noqa: BLE001
    # 迁移失败绝不能阻断插件加载：最坏情况是回到旧结构，插件照常运行
    _log(f"配置迁移跳过（异常），继续使用原配置：{type(exc).__name__}: {exc}", warning=True)
