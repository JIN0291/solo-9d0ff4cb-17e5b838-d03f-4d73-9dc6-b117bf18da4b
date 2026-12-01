"""FastAPI 应用装配：核验路由 + 线上发布路由。"""

from __future__ import annotations

import shutil
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from . import publishing, verification
from .state import DATA_DIR, GCC_BIN, _publish_store_dir


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    (DATA_DIR / "releases").mkdir(parents=True, exist_ok=True)
    _publish_store_dir().mkdir(parents=True, exist_ok=True)
    yield


app = FastAPI(
    title="发布核验与线上发布服务",
    description=(
        "按发布号接收单文件 C 源码，在两个干净目录、以不同的源码绝对路径各用 GCC "
        "编译一次；两个可执行文件逐字节一致才开放下载。换稿即关闭旧下载，"
        "旧核验代次过期后不会改写当前状态。\n\n"
        "线上发布：按发布号查询线上版/回退版/切换编号（初始 0）；两阶段上线"
        "（prepare 受理当前通过核验的产物、commit 凭所见编号提交），编号冲突则"
        "失败并保留现网；回退交换两版；设备从独立入口下载当前线上版，"
        "传输中的旧文件等传输结束再清理。"
    ),
    version="2.0.0",
    lifespan=lifespan,
)

app.include_router(verification.router)
app.include_router(publishing.router)


@app.get("/", tags=["meta"])
async def root() -> dict[str, str]:
    return {"service": "release-verify", "docs": "/docs"}


@app.get("/health", tags=["meta"])
async def health() -> dict[str, Any]:
    gcc = shutil.which(GCC_BIN)
    return {
        "status": "ok",
        "gcc": gcc,
        "data_dir": str(DATA_DIR),
        "publish_store": str(_publish_store_dir()),
    }
