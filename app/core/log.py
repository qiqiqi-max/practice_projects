"""
日志初始化

集中管理项目的日志输出行为，包括统一日志格式 注入 request_id 以及按配置输出到控制台和文件
业务代码只需要导入这里的 logger，就可以使用同一套日志能力"""

import sys

from loguru import logger

from app.conf.app_config import resolve_project_path
from app.conf.system_settings import LogOptions, system_config
from app.core.context import request_id_ctx_var

# 日志格式统一展示时间、级别、request_id 和调用位置，便于排查链路问题
log_format = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<magenta>request_id - {extra[request_id]}</magenta> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)


def inject_request_id(record):
    """把上下文中的 request_id 注入到每条日志的 extra 字段"""
    request_id = request_id_ctx_var.get()
    record["extra"]["request_id"] = request_id


# 移除 Loguru 默认的输出目标，避免和项目自定义配置重复打印
logger.remove()

# 生成带 request_id 注入能力的 logger，后续业务代码统一使用这个实例
logger = logger.patch(inject_request_id)


class LogSinks:
    """Stage inactive sinks before publishing a new logging configuration."""

    def __init__(self, options: LogOptions):
        self.ids = []
        self.active = False
        common = dict(format=log_format, filter=lambda _: self.active, diagnose=False)
        try:
            if options.console_enabled:
                self.ids.append(
                    logger.add(sys.stdout, level=options.console_level, **common)
                )
            if options.file_enabled:
                directory = resolve_project_path(options.directory)
                self.ids.append(
                    logger.add(
                        directory / "app.log",
                        level=options.file_level,
                        rotation=options.rotation,
                        retention=options.retention,
                        encoding="utf-8",
                        **common,
                    )
                )
        except Exception:
            self.close()
            raise

    def close(self):
        self.active = False
        for sink in self.ids:
            logger.remove(sink)
        self.ids.clear()

    def activate(self):
        global _sinks
        previous, _sinks = _sinks, self
        self.active = True
        if previous is not None:
            previous.close()


_sinks: LogSinks | None = None
LogSinks(system_config.current.logs).activate()
