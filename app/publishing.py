"""线上发布：上线（两阶段）、回退与设备独立下载入口。

术语
----
* 线上版（online）：设备当前应下载的版本。
* 回退版（rollback）：上一次成功切换前的线上版，仅在存在时可回退。
* 切换编号（switch_no）：每次成功上线/回退加一，初始为 0；请求方凭
  “所见编号”做乐观并发控制，编号已变则请求失败。

业务规则
--------
1. 上线分两步：
   - prepare（受理）：请求带核验代次、产物 SHA256、所见编号。仅当编号匹配、
     当前代次与请求代次一致且该代次产物核验通过、SHA256 与落盘产物实际摘要
     一致时才受理；受理时把“当前通过核验的产物”复制进内容寻址发布存储并
     记为 pending（已选中的文件）。此后换稿只影响核验目录，不影响已选中文件。
   - commit（提交）：仅复核所见编号；编号未变才把线上版换成 pending，原线上版
     留作回退版，编号 +1。编号已变则失败，线上版/回退版原样保留。
2. 回退必须带当前编号；编号不符即失败；有回退版才交换线上版与回退版，编号 +1。
3. 设备从独立入口 GET /devices/releases/{id}/current 下载“当前线上版”：
   新下载永远取发起请求那一刻的线上版；已受理的下载必须完整拿到该文件，
   即使传输期间发生切换——传输中的文件计入活动下载，清理时跳过，传输结束再清理。
4. 发布存储只保留线上版与回退版（外加一个待提交的 pending）；其余文件
   在每次切换后按引用回收，被活动下载持有的文件等传输结束后才删除。
"""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from .state import (
    DOWNLOAD_CHUNK_DELAY_SECONDS,
    RELEASES,
    STATE_LOCK,
    _sha256_file,
    _store_path_for_sha,
    _publish_store_dir,
    _validate_release_id,
)

router = APIRouter(tags=["publishing"])

SHA256_RE = r"^[a-f0-9]{64}$"

# release_id -> 发布状态（仅对至少接触过发布流程的发布号建项；
# 未建项的发布号对外呈现“编号 0、无线上版/回退版”的初始状态）。
PUBLISH: dict[str, "PublishState"] = {}
# 正在传输的发布存储文件：回收时跳过，等传输结束（finally）后再清理。
ACTIVE_DOWNLOADS: set[Path] = set()
DOWNLOAD_CHUNK = 64 * 1024


# --------------------------------------------------------------------------- #
# 请求 / 状态模型
# --------------------------------------------------------------------------- #


class PreparePublishRequest(BaseModel):
    generation: int = Field(..., ge=1, description="所见的核验代次")
    artifact_sha256: str = Field(..., description="所见产物的 SHA256（小写十六进制）")
    observed_switch: int = Field(..., ge=0, description="所见的切换编号")

    @field_validator("artifact_sha256")
    @classmethod
    def _sha_lower_hex(cls, v: str) -> str:
        if not re.fullmatch(SHA256_RE, v or ""):
            raise ValueError("artifact_sha256 必须是 64 位小写十六进制字符串")
        return v


class CommitPublishRequest(BaseModel):
    observed_switch: int = Field(..., ge=0, description="所见的切换编号")


class RollbackRequest(BaseModel):
    observed_switch: int = Field(..., ge=0, description="所见的切换编号")


@dataclass
class VersionEntry:
    """一个线上/回退版本的不可变描述。"""

    generation: int
    artifact_sha256: str
    source_filename: Optional[str]
    published_at: float
    via: str  # "publish"（上线）或 "rollback"（回退）

    def public(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PendingPublish:
    """prepare 受理后、commit 之前的待上线选中文件。"""

    generation: int
    artifact_sha256: str
    source_filename: Optional[str]
    store_path: str
    prepared_at: float
    observed_switch: int

    def public(self) -> dict[str, Any]:
        return asdict(self)


class PublishState:
    def __init__(self, release_id: str) -> None:
        self.release_id = release_id
        self.switch_no = 0
        self.online: Optional[VersionEntry] = None
        self.rollback: Optional[VersionEntry] = None
        self.pending: Optional[PendingPublish] = None

    def public(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "switch_no": self.switch_no,
            "online": self.online.public() if self.online else None,
            "rollback": self.rollback.public() if self.rollback else None,
            "pending": self.pending.public() if self.pending else None,
        }


# --------------------------------------------------------------------------- #
# 内容寻址存储与回收
# --------------------------------------------------------------------------- #


def _all_referenced_store_paths_locked() -> set[Path]:
    """收集所有发布号的线上版、回退版、pending 引用的存储文件。"""
    refs: set[Path] = set()
    for pub in PUBLISH.values():
        if pub.online is not None:
            refs.add(_store_path_for_sha(pub.online.artifact_sha256))
        if pub.rollback is not None:
            refs.add(_store_path_for_sha(pub.rollback.artifact_sha256))
        if pub.pending is not None:
            refs.add(Path(pub.pending.store_path))
    return refs


def _reap_store_locked() -> None:
    """回收发布存储中不再被任何版本/pending 引用、且没有活动下载的文件。

    调用方必须持有 STATE_LOCK。被活动下载持有的文件保留，等其传输结束的
    finally 中再次触发本函数时清理。
    """
    root = _publish_store_dir()
    if not root.exists():
        return
    refs = _all_referenced_store_paths_locked()
    for path in list(root.rglob("*")):
        if not path.is_file():
            continue
        if path in refs or path in ACTIVE_DOWNLOADS:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    # 清理变空的分片目录（如 aa/）。
    for directory in sorted(
        (p for p in root.rglob("*") if p.is_dir()), reverse=True
    ):
        try:
            next(directory.iterdir())
        except StopIteration:
            try:
                directory.rmdir()
            except OSError:
                pass
        except OSError:
            pass


async def _stage_artifact(src: Path, sha256_hex: str) -> Path:
    """把选中产物复制进内容寻址存储（已存在则跳过复制）。"""
    dest = _store_path_for_sha(sha256_hex)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.copyfile, src, dest)
    return dest


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #


@router.get("/releases/{release_id}/publish",
            summary="查询线上版、回退版与当前切换编号（初始编号为 0）")
async def get_publish(release_id: str) -> dict[str, Any]:
    try:
        _validate_release_id(release_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    async with STATE_LOCK:
        if release_id not in RELEASES:
            raise HTTPException(status_code=404, detail="发布号不存在")
        pub = PUBLISH.get(release_id)
        if pub is None:
            # 未发生过任何切换的初始状态。
            return {
                "release_id": release_id,
                "switch_no": 0,
                "online": None,
                "rollback": None,
                "pending": None,
            }
        return pub.public()


@router.post("/releases/{release_id}/publish/prepare",
             status_code=202,
             summary="上线第一步：受理并选中当前通过核验的产物")
async def prepare_publish(
    release_id: str, body: PreparePublishRequest
) -> dict[str, Any]:
    try:
        _validate_release_id(release_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    async with STATE_LOCK:
        rec = RELEASES.get(release_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="发布号不存在")
        pub = PUBLISH.setdefault(release_id, PublishState(release_id))

        # 1) 乐观锁：所见编号必须等于当前编号。
        if body.observed_switch != pub.switch_no:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"切换编号已变：所见={body.observed_switch}，"
                    f"当前={pub.switch_no}；请求失败，线上版与回退版保持不变。"
                ),
            )

        # 2) 必须存在“当前通过核验”的产物，且代次与请求一致。
        if (
            rec.status != "passed"
            or rec.artifact_path is None
            or not rec.artifact_path.exists()
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"当前没有通过核验的产物（状态={rec.status}，"
                    f"代次={rec.generation}），无法受理上线。"
                ),
            )
        if rec.generation != body.generation:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"核验代次已变：请求代次={body.generation}，"
                    f"当前代次={rec.generation}；请以当前代次重新发起。"
                ),
            )

        # 3) SHA256 必须与落盘产物的实际摘要一致（选中的就是当前这份产物）。
        actual_sha = await asyncio.to_thread(_sha256_file, rec.artifact_path)
        if actual_sha != body.artifact_sha256:
            raise HTTPException(
                status_code=409,
                detail=(
                    "产物 SHA256 不匹配：请求声明="
                    f"{body.artifact_sha256}，当前产物实际={actual_sha}。"
                ),
            )

        # 4) 受理：把选中产物复制到独立的发布存储。换稿只清理核验目录，
        #    已选中的文件不受影响，commit 前照常换稿/下载也不丢失。
        staged = await _stage_artifact(rec.artifact_path, actual_sha)
        pub.pending = PendingPublish(
            generation=rec.generation,
            artifact_sha256=actual_sha,
            source_filename=rec.filename,
            store_path=str(staged),
            prepared_at=time.time(),
            observed_switch=pub.switch_no,
        )
        # 新的 pending 取代旧 pending；旧 staging 若不再被引用立即回收。
        _reap_store_locked()
        payload = pub.public()
        payload["message"] = (
            f"已受理上线请求并选中第 {rec.generation} 代产物（sha256={actual_sha[:12]}…）。"
            "换稿不影响该选中文件；请在切换编号变化前调用 commit 完成上线。"
        )
        return payload


@router.post("/releases/{release_id}/publish/commit",
             status_code=200,
             summary="上线第二步：提交切换（编号已变则失败并保留现网）")
async def commit_publish(
    release_id: str, body: CommitPublishRequest
) -> dict[str, Any]:
    try:
        _validate_release_id(release_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    async with STATE_LOCK:
        if release_id not in RELEASES:
            raise HTTPException(status_code=404, detail="发布号不存在")
        pub = PUBLISH.get(release_id)
        if pub is None or pub.pending is None:
            raise HTTPException(
                status_code=409,
                detail="不存在已受理（prepare）的待上线请求，请先调用 prepare。",
            )

        # 提交时编号已变 -> 失败，保留当时的线上版和回退版（pending 也原样保留，
        # 由调用方决定是否以新编号重新 prepare）。
        if body.observed_switch != pub.switch_no:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"提交时切换编号已变：所见={body.observed_switch}，"
                    f"当前={pub.switch_no}；上线失败，线上版与回退版保持不变。"
                ),
            )

        pending = pub.pending
        if not Path(pending.store_path).exists():
            # 兜底：存储文件被外部破坏时绝不产生指向空文件的线上版。
            raise HTTPException(
                status_code=409,
                detail="待上线产物在发布存储中已不存在，受理失效，请重新 prepare。",
            )

        new_online = VersionEntry(
            generation=pending.generation,
            artifact_sha256=pending.artifact_sha256,
            source_filename=pending.source_filename,
            published_at=time.time(),
            via="publish",
        )
        previous_online = pub.online
        pub.online = new_online
        # 上线成功：原线上版留作回退版（首次上线时回退版为空）。
        pub.rollback = previous_online
        pub.pending = None
        pub.switch_no += 1
        # 线上只留线上版与回退版；传输中的旧文件等传输结束再清理。
        _reap_store_locked()

        payload = pub.public()
        payload["message"] = (
            f"上线成功：切换编号 {pub.switch_no - 1} -> {pub.switch_no}；"
            + (
                "原线上版已留作回退版。"
                if previous_online is not None
                else "本次为首次上线，暂无回退版。"
            )
        )
        return payload


@router.post("/releases/{release_id}/rollback",
             status_code=200,
             summary="回退：编号匹配且有回退版时交换两版，编号加一")
async def rollback(release_id: str, body: RollbackRequest) -> dict[str, Any]:
    try:
        _validate_release_id(release_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    async with STATE_LOCK:
        if release_id not in RELEASES:
            raise HTTPException(status_code=404, detail="发布号不存在")
        pub = PUBLISH.get(release_id)
        if pub is None:
            raise HTTPException(
                status_code=409, detail="当前没有线上版，也没有回退版可切换。"
            )

        if body.observed_switch != pub.switch_no:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"切换编号已变：所见={body.observed_switch}，"
                    f"当前={pub.switch_no}；回退失败，线上版与回退版保持不变。"
                ),
            )
        if pub.rollback is None:
            raise HTTPException(
                status_code=409,
                detail="不存在回退版（可能尚未发生过成功上线），无法回退。",
            )
        if pub.online is None:
            # 理论不可达：有回退版必有过线上版。防御性处理。
            raise HTTPException(status_code=409, detail="当前没有线上版，无法回退。")

        old_online, old_rollback = pub.online, pub.rollback
        swapped = VersionEntry(
            generation=old_rollback.generation,
            artifact_sha256=old_rollback.artifact_sha256,
            source_filename=old_rollback.source_filename,
            published_at=time.time(),
            via="rollback",
        )
        pub.online = swapped
        # 交换两版：原线上版成为新的回退版。
        pub.rollback = VersionEntry(
            generation=old_online.generation,
            artifact_sha256=old_online.artifact_sha256,
            source_filename=old_online.source_filename,
            published_at=time.time(),
            via="rollback",
        )
        pub.switch_no += 1
        _reap_store_locked()

        payload = pub.public()
        payload["message"] = (
            f"回退成功：切换编号 {pub.switch_no - 1} -> {pub.switch_no}，"
            "线上版与回退版已交换。"
        )
        return payload


@router.get("/debug/active-downloads",
            include_in_schema=False,
            summary="调试：当前活动设备下载引用的存储文件（自测用）")
async def debug_active_downloads() -> dict[str, Any]:
    async with STATE_LOCK:
        return {
            "active_downloads": sorted(str(p) for p in ACTIVE_DOWNLOADS),
            "count": len(ACTIVE_DOWNLOADS),
        }


@router.get("/devices/releases/{release_id}/current",
            summary="设备独立下载入口：取发起请求时的当前线上版")
async def device_download(release_id: str) -> StreamingResponse:
    try:
        _validate_release_id(release_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    async with STATE_LOCK:
        if release_id not in RELEASES:
            raise HTTPException(status_code=404, detail="发布号不存在")
        pub = PUBLISH.get(release_id)
        if pub is None or pub.online is None:
            raise HTTPException(
                status_code=409,
                detail="该发布号尚无线上版，设备暂无可下载文件。",
            )
        online = pub.online
        path = _store_path_for_sha(online.artifact_sha256)
        if not path.exists():
            raise HTTPException(
                status_code=409,
                detail="当前线上版文件缺失，请联系值班员重新上线。",
            )
        # 在锁内“选中”文件并登记活动下载：之后任何切换/回收都跳过它，
        # 保证已受理的下载能完整取得选中的文件。
        ACTIVE_DOWNLOADS.add(path)
        size = path.stat().st_size
        switch_no = pub.switch_no

    async def generate():
        try:
            # 延迟模式（仅自测）下使用极小分块，制造多个可观测的在途等待点，
            # 避免小文件被 socket 缓冲一次性发完。
            chunk_size = 32 if DOWNLOAD_CHUNK_DELAY_SECONDS > 0 else DOWNLOAD_CHUNK

            def _chunks():
                with path.open("rb") as fh:
                    while True:
                        block = fh.read(chunk_size)
                        if not block:
                            break
                        yield block

            for chunk in _chunks():
                if DOWNLOAD_CHUNK_DELAY_SECONDS > 0:
                    # 仅自测用：拉长在途窗口（含首个分块），验证跨切换下载
                    # 的完整性保护。
                    await asyncio.sleep(DOWNLOAD_CHUNK_DELAY_SECONDS)
                yield chunk
        finally:
            # 传输结束（含客户端断开）才释放引用，并顺手完成延迟清理。
            async with STATE_LOCK:
                ACTIVE_DOWNLOADS.discard(path)
                _reap_store_locked()

    headers = {
        "Content-Disposition": (
            f'attachment; filename="{release_id}-switch{switch_no}-'
            f'{online.artifact_sha256[:12]}.bin"'
        ),
        "X-Release-Id": release_id,
        "X-Switch-No": str(switch_no),
        "X-Artifact-Sha256": online.artifact_sha256,
        "Content-Length": str(size),
    }
    return StreamingResponse(
        generate(),
        status_code=200,
        media_type="application/octet-stream",
        headers=headers,
    )
