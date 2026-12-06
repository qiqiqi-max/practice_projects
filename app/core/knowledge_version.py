"""Shared names for the physical resources used by a knowledge version."""

import re

LEGACY_VERSION = "legacy"
VERSION_ID = r"[0-9a-f]{32}"


def versioned_name(name: str, version: str) -> str:
    if version == LEGACY_VERSION:
        return name
    if not re.fullmatch(VERSION_ID, version):
        raise ValueError("无效的知识库版本")
    return f"{name}_{version}"
