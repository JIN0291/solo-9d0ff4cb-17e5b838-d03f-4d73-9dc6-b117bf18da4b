"""进程内共享状态、配置与路径辅助。

核验模块（verification）与线上发布模块（publishing）共用同一把异步锁、
发布号字典与落盘目录约定，保证“换稿 / 核验 / 上线 / 回退 / 下载”之间
的所有状态变更串行化。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Optional

# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data")).resolve()
GCC_BIN = os.environ.get("GCC_BIN", "gcc")
GCC_ARGS = ["-O2", "-std=c11", "-Wall"]
MAX_SOURCE_BYTES = int(os.environ.get("MAX_SOURCE_BYTES", str(1024 * 1024)))
# 核验开始前的固定等待秒数，仅用于演示/自测“换稿交错”。生产可设为 0。
VERIFY_DELAY_SECONDS = float(os.environ.get("VERIFY_DELAY_SECONDS", "0"))
COMPILE_TIMEOUT = int(os.environ.get("COMPILE_TIMEOUT", "120"))
# 设备下载每个分块后的额外等待秒数，仅用于自测稳定制造“传输在途”窗口；
# 生产保持默认 0，不影响正常下载吞吐。
DOWNLOAD_CHUNK_DELAY_SECONDS = float(
    os.environ.get("DOWNLOAD_CHUNK_DELAY_SECONDS", "0")
)

RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
RELEASE_STATUS = ("uploaded", "verifying", "passed", "failed", "mismatch")

# 保护 RELEASES / PUBLISH 字典与各发布号内部状态的全局异步锁。
# 协程内关键区均不做阻塞操作（磁盘读写通过线程池），单把锁足够。
STATE_LOCK = asyncio.Lock()
# 后台任务的强引用集合：asyncio 仅弱持有 task，换稿后 running_task 被替换时，
# 旧任务若失去唯一引用会在运行途中被 GC 回收。任务结束后自行出集。
BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #


class ReleaseRecord:
    """单个发布号的核验侧全部可变状态（线上发布状态见 publishing.PublishState）。"""

    def __init__(self, release_id: str) -> None:
        self.release_id = release_id
        self.generation = 0
        self.filename: Optional[str] = None
        self.source_sha256: Optional[str] = None
        self.source_size: int = 0
        self.uploaded_at: Optional[float] = None
        self.status: str = "uploaded"
        self.artifact_path: Optional[Path] = None  # 仅校验通过时存在
        self.latest_result: Optional[dict[str, Any]] = None
        # 当前在跑的核验任务（每个发布号同一时刻最多一个，换稿不取消旧任务，
        # 而是以 generation 判定结果归属）。
        self.running_task: Optional[asyncio.Task[None]] = None

    def public_state(self) -> dict[str, Any]:
        """返回可直接序列化的对外状态。"""
        return {
            "release_id": self.release_id,
            "generation": self.generation,
            "status": self.status,
            "filename": self.filename,
            "source_size": self.source_size,
            "source_sha256": self.source_sha256,
            "uploaded_at": self.uploaded_at,
            "download_open": self.artifact_path is not None,
            "latest_verification": self.latest_result,
        }


# 核验侧记录：release_id -> ReleaseRecord
RELEASES: dict[str, ReleaseRecord] = {}


# --------------------------------------------------------------------------- #
# 路径与辅助
# --------------------------------------------------------------------------- #


def _release_dir(release_id: str) -> Path:
    return DATA_DIR / "releases" / release_id


def _snapshot_dir(release_id: str, generation: int) -> Path:
    return _release_dir(release_id) / f"gen{generation}"


def _artifact_path(release_id: str, generation: int) -> Path:
    return _release_dir(release_id) / f"artifact-gen{generation}.bin"


def _publish_store_dir() -> Path:
    """线上发布产物的内容寻址存储根目录（与核验目录相互独立，换稿清理不影响它）。"""
    return DATA_DIR / "publish"


def _store_path_for_sha(sha256_hex: str) -> Path:
    return _publish_store_dir() / sha256_hex[:2] / sha256_hex


def _validate_release_id(release_id: str) -> None:
    if not RELEASE_ID_RE.fullmatch(release_id):
        raise ValueError(
            "release_id 仅允许 1-64 位字母、数字、点、下划线、短横线，以避免路径穿越"
        )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
