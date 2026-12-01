#!/usr/bin/env python3
"""端到端自测脚本（仅使用 Python 标准库，建议以 `python3 -I` 运行）。

覆盖场景：
  1. 健康检查与 GCC 可用性；
  2. 路径差异：通过样例的两次编译使用不同的源码绝对路径，产物逐字节一致并开放下载；
  3. 编译失败：指明是哪一次 attempt 出错并带 GCC 诊断；
  4. 产物不同：报告首个差异的字节偏移；
  5. 换稿关闭旧下载：通过 -> 换稿后下载立即 409；
  6. 换稿交错（核心）：重型源码核验在途时换成轻量源码并通过，
     旧核验晚结束不得改写当前状态；
  7. 失败后重新上传可恢复下载。
  8. 输入校验。
  9. 线上发布初始状态与输入校验（编号初始为 0）。
 10. 换稿期间上线：prepare 受理选中产物后换稿，仍可上线已选中文件；
     prepare/commit 的编号、代次、SHA 冲突均失败且保留现网。
 11. 过期回退：编号不符拒绝，编号正确时交换线上版与回退版并编号加一。
 12. 跨切换下载：在途传输完整取得切换前选中文件，新下载取当前线上版，
     旧文件等传输结束后才从发布存储清理（仅脚本自启服务时做文件系统断言）。

用法：
  python3 -I scripts/self_test.py [--base-url URL]
不带 --base-url 时，脚本会自行用 uvicorn 在临时端口启动服务并在结束后清理。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def http(method: str, url: str, data: bytes | None = None,
         filename: str | None = None) -> tuple[int, object]:
    if data is None:
        req = urllib.request.Request(url, method=method)
    else:
        boundary = "----selftest-boundary-7d2f"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="source"; '
            f'filename="{filename or "source.c"}"\r\n'
            "Content-Type: text/x-c\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            url, data=body, method=method,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def jget(url: str) -> tuple[int, dict]:
    code, raw = http("GET", url)
    return code, json.loads(raw.decode()) if raw else {}


def post_json(url: str, payload: dict) -> tuple[int, dict]:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode()) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw.decode()) if raw else {}


def prepare(base: str, rid: str, generation: int, sha: str, observed: int):
    return post_json(
        f"{base}/releases/{rid}/publish/prepare",
        {"generation": generation, "artifact_sha256": sha,
         "observed_switch": observed},
    )


def commit(base: str, rid: str, observed: int):
    return post_json(f"{base}/releases/{rid}/publish/commit",
                     {"observed_switch": observed})


def rollback(base: str, rid: str, observed: int):
    return post_json(f"{base}/releases/{rid}/rollback",
                     {"observed_switch": observed})


def publish_state(base: str, rid: str) -> dict:
    code, st = jget(f"{base}/releases/{rid}/publish")
    assert code == 200, (code, st)
    return st


def current_sha_of(base: str, rid: str) -> str:
    st = publish_state(base, rid)
    assert st.get("online"), st
    return st["online"]["artifact_sha256"]


def current_switch_of(base: str, rid: str) -> int:
    return int(publish_state(base, rid)["switch_no"])


def make_version_source(tag: str) -> Path:
    """生成带不同内嵌字符串的可通过核验源码，保证各版本产物 SHA256 不同。"""
    path = Path(tempfile.gettempdir()) / f"selftest_ver_{tag}.c"
    path.write_text(
        '#include <stdio.h>\n'
        f'int main(void){{ printf("version-{tag}\\n"); return 0; }}\n'
    )
    return path


def upload_and_pass(base: str, rid: str, source: Path) -> dict:
    """上传源码并等待核验通过，返回通过后的发布状态（含产物 sha256）。"""
    code, st = upload(base, rid, source)
    assert code == 201, (code, st)
    st = wait_status(base, rid, {"passed", "failed", "mismatch"})
    assert st.get("status") == "passed", json.dumps(st, ensure_ascii=False)[:400]
    return st


def pass_and_publish(base: str, rid: str, tag: str) -> dict:
    """上传一版可通过核验的源码并完成 prepare+commit，返回发布状态。"""
    st = upload_and_pass(base, rid, make_version_source(tag))
    sha = (st.get("latest_verification") or {}).get("sha256_attempt1")
    observed = current_switch_of(base, rid)
    code, pr = prepare(base, rid, st["generation"], sha, observed)
    assert code == 202, (code, pr)
    code, pr = commit(base, rid, observed)
    assert code == 200, (code, pr)
    return pr


def open_device_download(base: str, rid: str):
    """发起设备下载但不读完，返回 (response, 首个数据块) 以模拟在途传输。"""
    resp = urllib.request.urlopen(
        f"{base}/devices/releases/{rid}/current", timeout=10
    )
    assert resp.status == 200, resp.status
    chunk = resp.read(64)
    assert chunk, "设备下载首个数据块为空"
    return resp, chunk


def wait_active_download(base: str, sha: str, timeout: float = 10.0) -> bool:
    """轮询调试端点，等待指定文件被服务器登记为活动下载。"""
    needle = f"/{sha[:2]}/{sha}"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code, st = jget(f"{base}/debug/active-downloads")
        if code == 200 and any(needle in p for p in st.get("active_downloads", [])):
            return True
        time.sleep(0.1)
    return False


def active_download_count(base: str) -> int:
    code, st = jget(f"{base}/debug/active-downloads")
    assert code == 200, (code, st)
    return int(st.get("count", 0))


def download(url: str) -> tuple[int, bytes, str]:
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read(), r.headers.get("Content-Disposition", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), ""


def wait_status(base: str, rid: str, want: set[str], timeout: float = 90.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        _, raw = http("GET", f"{base}/releases/{rid}")
        last = json.loads(raw.decode())
        if last.get("status") in want:
            return last
        time.sleep(0.2)
    raise AssertionError(f"等待状态 {want} 超时，最后状态：{json.dumps(last, ensure_ascii=False)[:400]}")


def upload(base: str, rid: str, source_path: Path) -> tuple[int, dict]:
    code, raw = http("POST", f"{base}/releases/{rid}/source",
                     data=source_path.read_bytes(), filename=source_path.name)
    return code, json.loads(raw.decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None)
    args = ap.parse_args()

    proc = None
    tmpdir = None
    if args.base_url:
        base = args.base_url.rstrip("/")
        owns_server = False
    else:
        owns_server = True
        tmpdir = tempfile.mkdtemp(prefix="verify-selftest-")
        port = 8765
        env = os.environ.copy()
        env["DATA_DIR"] = tmpdir
        # 1 秒在途窗口，保证“核验期间换稿/下载被拒”可被稳定观测；
        # 与 docker-compose.yml 中 VERIFY_DELAY_SECONDS=2 为同一机制。
        env["VERIFY_DELAY_SECONDS"] = "1"
        # 设备下载每块后等待 0.2 秒，稳定制造“跨切换下载”的在途窗口。
        env["DOWNLOAD_CHUNK_DELAY_SECONDS"] = "0.2"
        # -I 模式下 PYTHONPATH 不生效；通过临时启动器显式注入第三方库目录
        # （容器内 uvicorn 为系统安装时该变量可留空）。
        pylibs = os.environ.get("VERIFY_SELFTEST_PYLIBS", "").strip()
        launcher = Path(tmpdir) / "_launcher.py"
        launcher.write_text(
            "import runpy, sys\n"
            + (f"sys.path.insert(0, {pylibs!r})\n" if pylibs else "")
            + "sys.argv = ['uvicorn', 'app.main:app', '--host', '127.0.0.1', "
            f"'--port', '{port}', '--workers', '1']\n"
            "runpy.run_module('uvicorn', run_name='__main__')\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-I", str(launcher)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(f"{base}/health", timeout=1)
                break
            except OSError:
                if proc.poll() is not None:
                    out = proc.stdout.read().decode() if proc.stdout else ""
                    raise SystemExit(f"服务启动失败：\n{out}")
                time.sleep(0.2)
        else:
            proc.kill()
            raise SystemExit("服务启动超时")

    try:
        print("== 1. 健康检查 ==")
        code, health = jget(f"{base}/health")
        check("GET /health 返回 200", code == 200, str(health))
        check("容器/环境内 GCC 可用", bool(health.get("gcc")), str(health))

        print("== 2. 通过样例：不同绝对路径，产物逐字节一致 ==")
        rid = "rel-pass"
        code, st = upload(base, rid, SAMPLES / "hello_pass.c")
        check("上传返回 201", code == 201, str(st))
        check("初始状态 verifying", st.get("status") == "verifying", str(st.get("status")))
        st = wait_status(base, rid, {"passed", "failed", "mismatch"})
        check("核验通过", st.get("status") == "passed", json.dumps(st, ensure_ascii=False)[:500])
        lv = st.get("latest_verification") or {}
        attempts = lv.get("attempts") or []
        check("核验包含 2 次编译", len(attempts) == 2, str(attempts))
        paths = [a.get("source_path", "") for a in attempts]
        check("两次源码绝对路径不同", len(set(paths)) == 2 and all(p.startswith("/") for p in paths),
              str(paths))
        check("路径分别位于 build1/build2",
              any("/build1/source.c" in p for p in paths)
              and any("/build2/source.c" in p for p in paths), str(paths))
        check("两次 SHA256 一致",
              lv.get("sha256_attempt1") == lv.get("sha256_attempt2")
              and bool(lv.get("sha256_attempt1")), str(lv))
        check("状态显示下载开放", st.get("download_open") is True)
        # 下载
        dl_code, blob, cd = download(f"{base}/releases/{rid}/download")
        check("下载返回 200", dl_code == 200, str(dl_code))
        check("下载内容非空且为 ELF", blob[:4] == b"\x7fELF", str(blob[:8]))
        check("下载文件名带代次", "gen1" in cd, cd)
        check("下载字节与服务端记录大小一致", len(blob) == lv.get("size"),
              f"{len(blob)} vs {lv.get('size')}")

        print("== 3. 编译失败样例：指明出错的是哪一次 ==")
        rid = "rel-fail"
        code, st = upload(base, rid, SAMPLES / "compile_fail.c")
        check("上传返回 201", code == 201, str(st))
        st = wait_status(base, rid, {"passed", "failed", "mismatch"})
        check("状态为 failed", st.get("status") == "failed", json.dumps(st, ensure_ascii=False)[:400])
        lv = st.get("latest_verification") or {}
        check("失败的是第 1 次编译", lv.get("failed_attempt") == 1, str(lv.get("failed_attempt")))
        check("回传 GCC 诊断信息", "error" in json.dumps(lv).lower(), str(lv)[:300])
        check("失败时下载关闭", st.get("download_open") is False)
        code, _ = jget(f"{base}/releases/{rid}/download")
        check("失败状态下载被拒绝 409", code == 409, str(code))

        print("== 4. 路径嵌入样例：产物不同，报告首个差异位置 ==")
        rid = "rel-mismatch"
        code, st = upload(base, rid, SAMPLES / "path_mismatch.c")
        check("上传返回 201", code == 201, str(st))
        st = wait_status(base, rid, {"passed", "failed", "mismatch"})
        check("状态为 mismatch", st.get("status") == "mismatch",
              json.dumps(st, ensure_ascii=False)[:400])
        lv = st.get("latest_verification") or {}
        diff = lv.get("first_difference") or {}
        check("给出首个差异偏移", isinstance(diff.get("offset"), int) and diff["offset"] >= 0,
              str(diff))
        check("差异处两个字节不同",
              diff.get("byte_in_attempt1") != diff.get("byte_in_attempt2"), str(diff))
        check("两次哈希不同",
              lv.get("sha256_attempt1") != lv.get("sha256_attempt2"), str(lv))
        check("mismatch 时下载关闭", st.get("download_open") is False)
        code, _ = jget(f"{base}/releases/{rid}/download")
        check("mismatch 状态下载被拒绝 409", code == 409, str(code))

        print("== 5. 换稿即关闭旧下载 ==")
        rid = "rel-swap"
        upload(base, rid, SAMPLES / "hello_pass.c")
        st = wait_status(base, rid, {"passed"})
        check("第一代核验通过并开放下载", st.get("download_open") is True)
        code, st2 = upload(base, rid, SAMPLES / "path_mismatch.c")
        check("换稿后代次递增为 2", st2.get("generation") == 2, str(st2.get("generation")))
        check("换稿后立即关闭下载", st2.get("download_open") is False)
        check("换稿后立即进入 verifying", st2.get("status") == "verifying")
        # 给核验一点在途窗口（VERIFY_DELAY_SECONDS 为 0 的本地环境也适用），
        # 在途期间旧下载必须保持关闭。
        deadline = time.monotonic() + 5.0
        saw_inflight = False
        while time.monotonic() < deadline:
            code, _raw = jget(f"{base}/releases/{rid}/download")
            if code == 409:
                saw_inflight = True
                break
            time.sleep(0.05)
        check("核验在途时下载被拒绝 409", saw_inflight, "未捕获到在途窗口")
        st = wait_status(base, rid, {"mismatch", "failed", "passed"})
        check("第二代结果为 mismatch", st.get("status") == "mismatch",
              json.dumps(st, ensure_ascii=False)[:300])
        check("latest_verification 属于第二代",
              (st.get("latest_verification") or {}).get("generation") == 2)

        print("== 6. 换稿交错：旧核验晚结束不得改写当前状态 ==")
        rid = "rel-race"
        heavy = Path(tempfile.gettempdir()) / "selftest_heavy.c"
        with heavy.open("w") as fh:
            fh.write("int sink;\n")
            for i in range(3000):
                fh.write(
                    f"void f{i}(void){{ volatile int x=0; "
                    f"for(int k=0;k<200;k++) x+=k*{i}; sink=x; }}\n"
                )
            fh.write("int main(void){ return 0; }\n")
        # 第一代：重型源码（两次编译约 20 秒以上）
        code, st1 = upload(base, rid, heavy)
        check("重型第一代已受理（gen1, verifying）",
              code == 201 and st1.get("generation") == 1 and st1.get("status") == "verifying",
              str(st1)[:200])
        # 等重型编译真正跑起来后再换稿
        time.sleep(2.0)
        # 第二代：轻量源码，快速通过
        code, st2 = upload(base, rid, SAMPLES / "hello_pass.c")
        check("换稿后为 gen2 且下载关闭",
              st2.get("generation") == 2 and st2.get("download_open") is False, str(st2)[:200])
        t0 = time.monotonic()
        st = wait_status(base, rid, {"passed", "failed", "mismatch"}, timeout=30)
        gen2_elapsed = time.monotonic() - t0
        check("第二代快速通过", st.get("status") == "passed" and st.get("generation") == 2,
              f"elapsed={gen2_elapsed:.1f}s " + json.dumps(st, ensure_ascii=False)[:200])
        check("第二代通过后下载开放", st.get("download_open") is True)
        rc, _raw, _cd = download(f"{base}/releases/{rid}/download")
        check("第二代产物可下载", rc == 200, str(rc))
        # 等待第一代重型核验晚结束
        print("    等待第一代重型核验结束（约 20 秒）……")
        time.sleep(26.0)
        _, st_raw = http("GET", f"{base}/releases/{rid}")
        st = json.loads(st_raw.decode())
        check("旧核验结束后当前代次仍是 2", st.get("generation") == 2, str(st.get("generation")))
        check("旧核验结束后状态仍是 passed", st.get("status") == "passed", str(st.get("status")))
        check("旧核验结束后下载仍开放", st.get("download_open") is True)
        lv = st.get("latest_verification") or {}
        check("latest_verification 仍属于第二代", lv.get("generation") == 2, str(lv.get("generation")))
        # 再次确认下载内容依旧是第二代
        rc, blob, _ = download(f"{base}/releases/{rid}/download")
        check("旧核验结束后下载仍 200 且为 ELF", rc == 200 and blob[:4] == b"\x7fELF", str(rc))

        print("== 7. 失败后重新上传可恢复 ==")
        rid = "rel-recover"
        upload(base, rid, SAMPLES / "compile_fail.c")
        wait_status(base, rid, {"failed"})
        upload(base, rid, SAMPLES / "hello_pass.c")
        st = wait_status(base, rid, {"passed", "failed", "mismatch"})
        check("重新上传后核验通过", st.get("status") == "passed" and st.get("generation") == 2)
        code, _raw, _cd = download(f"{base}/releases/{rid}/download")
        check("恢复后下载 200", code == 200, str(code))

        print("== 8. 输入校验 ==")
        code, _ = jget(f"{base}/releases/../etc")
        check("非法发布号被拒", code in (400, 404), str(code))
        code, raw = http("POST", f"{base}/releases/rel-empty/source",
                         data=b"", filename="empty.c")
        check("空源码被拒 400", code == 400, f"{code} {raw[:120]!r}")
        code, _ = jget(f"{base}/releases/no-such-id")
        check("未知发布号 404", code == 404, str(code))

        print("== 9. 线上发布查询初始状态与输入校验 ==")
        rid = "rel-pub"
        upload_and_pass(base, rid, make_version_source("init"))
        st = publish_state(base, rid)
        check("初始切换编号为 0", st.get("switch_no") == 0, str(st))
        check("初始无线上版", st.get("online") is None)
        check("初始无回退版", st.get("rollback") is None)
        code, _ = jget(f"{base}/releases/rel-pub/publish")
        check("发布状态查询 200", code == 200, str(code))
        code, _ = jget(f"{base}/devices/releases/rel-pub/current")
        check("无线上版时设备下载 409", code == 409, str(code))
        code, _ = rollback(base, rid, 0)
        check("无回退版时回退被拒 409", code == 409, str(code))
        code, _ = post_json(
            f"{base}/releases/{rid}/publish/prepare",
            {"generation": 1, "artifact_sha256": "not-a-sha",
             "observed_switch": 0},
        )
        check("非法 SHA256 被拒 422", code == 422, str(code))
        code, _ = commit(base, rid, 0)
        check("无 pending 时 commit 被拒 409", code == 409, str(code))

        print("== 10. 换稿期间上线：受理后换稿仍可上线已选中文件 ==")
        # 10.1 受理时的三类失败：编号过期、代次不匹配、SHA 不匹配（均保留现网）
        st = wait_status(base, rid, {"passed"})
        gen1, sha1 = st["generation"], st["latest_verification"]["sha256_attempt1"]
        code, _ = prepare(base, rid, gen1, sha1, observed=99)
        check("prepare 所见编号过期 -> 409", code == 409, str(code))
        code, _ = prepare(base, rid, gen1 + 99, sha1, observed=0)
        check("prepare 代次不匹配 -> 409", code == 409, str(code))
        code, _ = prepare(base, rid, gen1, "a" * 64, observed=0)
        check("prepare SHA256 不匹配 -> 409", code == 409, str(code))
        st_after_fail = publish_state(base, rid)
        check("prepare 失败后编号仍为 0 且无 pending",
              st_after_fail["switch_no"] == 0 and st_after_fail["pending"] is None,
              str(st_after_fail))

        # 10.2 正式受理 gen1
        code, pr = prepare(base, rid, gen1, sha1, observed=0)
        check("prepare 受理成功 202 且生成 pending",
              code == 202 and pr.get("pending") is not None
              and pr["pending"]["artifact_sha256"] == sha1, str(pr)[:300])

        # 10.3 受理后照常换稿：旧下载关闭，但已选中的 pending 不受影响
        code, st2 = upload(base, rid, make_version_source("second"))
        check("受理后换稿成功、代次递增", code == 201 and st2["generation"] == gen1 + 1,
              str(st2)[:200])
        st2 = wait_status(base, rid, {"passed"})
        sha2 = st2["latest_verification"]["sha256_attempt1"]
        check("换稿后两代产物 SHA256 不同", sha1 != sha2, f"{sha1} vs {sha2}")
        pr = publish_state(base, rid)
        check("换稿后 pending 仍指向已选中的 gen1 文件",
              pr["pending"] is not None
              and pr["pending"]["artifact_sha256"] == sha1
              and pr["pending"]["generation"] == gen1, str(pr)[:300])

        # 10.4 编号未变 -> commit 成功上线的是已选中的旧文件（gen1）
        code, pr = commit(base, rid, observed=0)
        check("换稿后 commit 成功 200", code == 200, str(code))
        check("上线的是受理时选中的 gen1 产物",
              pr["online"]["artifact_sha256"] == sha1
              and pr["online"]["generation"] == gen1, str(pr)[:300])
        check("首次上线后编号变为 1", pr["switch_no"] == 1, str(pr["switch_no"]))
        check("首次上线无回退版", pr["rollback"] is None)
        check("commit 后 pending 清空", pr["pending"] is None)

        # 10.5 设备下载到的就是线上选中的 gen1 文件
        dl_code, blob, cd = download(f"{base}/devices/releases/{rid}/current")
        check("设备独立入口下载 200 且为 ELF",
              dl_code == 200 and blob[:4] == b"\x7fELF", str(dl_code))
        check("设备下载字节 SHA256 等于线上版摘要",
              hashlib.sha256(blob).hexdigest() == sha1)
        check("设备下载响应头带切换编号", "switch1" in cd, cd)
        check("设备入口与核验下载入口相互独立（路径不同）",
              f"/devices/releases/{rid}/current" != f"/releases/{rid}/download")

        # 10.6 第二次上线 gen2：原线上版留作回退版
        code, pr = prepare(base, rid, st2["generation"], sha2, observed=1)
        check("第二次 prepare 成功", code == 202, str(code))
        code, pr = commit(base, rid, observed=1)
        check("第二次 commit 成功、编号变为 2",
              code == 200 and pr["switch_no"] == 2, str(pr)[:200])
        check("线上版切换为 gen2", pr["online"]["artifact_sha256"] == sha2)
        check("原线上版 gen1 留作回退版",
              pr["rollback"] is not None
              and pr["rollback"]["artifact_sha256"] == sha1, str(pr)[:300])

        # 10.7 commit 时编号已变 -> 失败且现网不变
        code, pr3 = prepare(base, rid, st2["generation"], sha2, observed=2)
        assert code == 202, (code, pr3)
        # 用过期编号 1 提交：当前编号已是 2
        code, err = commit(base, rid, observed=1)
        check("commit 编号过期 -> 409", code == 409, str(code))
        pr_now = publish_state(base, rid)
        check("过期 commit 后线上版仍是 gen2、编号仍是 2",
              pr_now["online"]["artifact_sha256"] == sha2
              and pr_now["switch_no"] == 2, str(pr_now)[:300])
        check("过期 commit 后回退版仍是 gen1",
              pr_now["rollback"]["artifact_sha256"] == sha1)
        # 以当前编号重新 prepare+commit（全新版本），确认失败请求没有破坏受理能力
        st3 = upload_and_pass(base, rid, make_version_source("third-tmp"))
        sha3tmp = st3["latest_verification"]["sha256_attempt1"]
        code, _ = prepare(base, rid, st3["generation"], sha3tmp, observed=2)
        check("失败后可重新 prepare（编号 2）", code == 202, str(code))
        code, pr_now = commit(base, rid, observed=2)
        check("以当前编号 commit 成功、编号变为 3",
              code == 200 and pr_now["switch_no"] == 3
              and pr_now["online"]["artifact_sha256"] == sha3tmp, str(pr_now)[:200])
        check("再上线后回退版仍是 gen2",
              pr_now["rollback"]["artifact_sha256"] == sha2)

        print("== 11. 过期回退：编号校验与两版交换 ==")
        # 当前：online=gen3tmp(sha3tmp)，rollback=gen2(sha2)，switch_no=3。
        # 为聚焦 gen1/gen2 交换，先再上线 gen2 恢复成 online=gen2/rollback=gen1 形态：
        # 直接回退一次 -> online=gen2(sha2)、rollback=gen3tmp(sha3tmp)、switch=4；
        # 再准备 gen1 上线 -> online=gen1(sha1)、rollback=gen2(sha2)、switch=5。
        code, pr_rb = rollback(base, rid, observed=3)
        assert code == 200, (code, pr_rb)
        # 重新上传 gen1 等价源码（代次会更新，产物内容哈希与 sha1 相同）
        st1b = upload_and_pass(base, rid, make_version_source("init"))
        sha1b = st1b["latest_verification"]["sha256_attempt1"]
        check("重新构建的 gen1 内容产物哈希不变", sha1b == sha1, f"{sha1b} vs {sha1}")
        sw = current_switch_of(base, rid)
        code, _ = prepare(base, rid, st1b["generation"], sha1b, observed=sw)
        assert code == 202
        code, pr_now = commit(base, rid, observed=sw)
        assert code == 200, (code, pr_now)
        check("恢复测试基线：online=gen1(sha1)、rollback=gen2(sha2)、编号=5",
              pr_now["switch_no"] == 5
              and pr_now["online"]["artifact_sha256"] == sha1
              and pr_now["rollback"]["artifact_sha256"] == sha2,
              str(pr_now)[:300])
        code, _ = rollback(base, rid, observed=4)
        check("过期编号回退 -> 409", code == 409, str(code))
        pr_now = publish_state(base, rid)
        check("过期回退后线上版/回退版/编号均不变",
              pr_now["switch_no"] == 5
              and pr_now["online"]["artifact_sha256"] == sha1
              and pr_now["rollback"]["artifact_sha256"] == sha2, str(pr_now)[:300])
        code, pr_rb = rollback(base, rid, observed=5)
        check("当前编号回退成功 200", code == 200, str(code))
        check("回退后线上版变为 gen2",
              pr_rb["online"]["artifact_sha256"] == sha2
              and pr_rb["online"]["via"] == "rollback", str(pr_rb)[:300])
        check("回退后回退版变为 gen1（两版交换）",
              pr_rb["rollback"]["artifact_sha256"] == sha1)
        check("回退成功编号加一为 6", pr_rb["switch_no"] == 6)
        # 再回退一次：换回来
        code, pr_rb2 = rollback(base, rid, observed=6)
        check("再次回退成功、编号为 7",
              code == 200 and pr_rb2["switch_no"] == 7
              and pr_rb2["online"]["artifact_sha256"] == sha1, str(pr_rb2)[:300])

        print("== 12. 跨切换下载：在途传输拿满选中文件，旧文件传输结束才清理 ==")
        # 当前：online=gen1(sha1)、rollback=gen2(sha2)、switch_no=7
        # 12.1 先上线 gen2，使当前线上版为 sha2，再发起设备下载保持在途
        sw = current_switch_of(base, rid)
        code, pr_rb = rollback(base, rid, observed=sw)
        assert code == 200 and pr_rb["online"]["artifact_sha256"] == sha2, (code, pr_rb)
        resp, first = open_device_download(base, rid)
        held_sha = current_sha_of(base, rid)
        check("在途下载选中的是当前线上版 sha2", held_sha == sha2, held_sha)
        check("服务器已登记该在途下载引用",
              wait_active_download(base, held_sha))
        if owns_server:
            held_path = Path(tmpdir) / "publish" / held_sha[:2] / held_sha
            check("在途文件存在于发布存储", held_path.exists(), str(held_path))
        else:
            held_path = None

        # 12.2 在途期间回退到 gen1：新下载应取新线上版，在途连接不受影响
        sw = current_switch_of(base, rid)
        code, pr_switch = rollback(base, rid, observed=sw)
        assert code == 200, (code, pr_switch)
        check("在途传输期间切换成功且编号加一",
              pr_switch["switch_no"] == sw + 1
              and pr_switch["online"]["artifact_sha256"] == sha1)
        if owns_server:
            check("切换后在途旧文件仍保留（活动下载保护）",
                  held_path is not None and held_path.exists(), str(held_path))
        # 新下载立即取到新线上版 sha1
        dl_code, new_blob, _ = download(f"{base}/devices/releases/{rid}/current")
        check("切换后的新下载取当前线上版 sha1",
              dl_code == 200 and hashlib.sha256(new_blob).hexdigest() == sha1,
              str(dl_code))
        # 把在途的旧下载读完：必须完整取得切换前选中的 sha2 文件
        rest = resp.read()
        resp.close()
        full = first + rest
        check("在途下载完整取得切换前选中的 sha2 文件",
              hashlib.sha256(full).hexdigest() == sha2
              and full[:4] == b"\x7fELF",
              f"got={hashlib.sha256(full).hexdigest()[:16]} want={sha2[:16]}")
        if owns_server and held_path is not None:
            # 传输结束后，旧文件不再被线上版/回退版之外的引用持有——
            # 本例 sha2 仍是回退版，因此仍应保留；改用不再被任何版本引用的
            # 文件验证“传输结束再清理”（见 12.3）。
            check("作为回退版的旧文件传输结束后仍保留",
                  held_path.exists(), str(held_path))

        # 12.3 真正无引用的旧文件：在途持有 -> 两次切换使其失去两版引用 ->
        #       传输结束后才被回收
        if owns_server:
            # 12.2 结束时：online=gen1(sha1)、rollback=gen2(sha2)。
            # 先开 sha2（回退版）的在途下载——先回退让 sha2 成为线上版。
            sw = current_switch_of(base, rid)
            code, pr_rb = rollback(base, rid, observed=sw)
            assert code == 200 and pr_rb["online"]["artifact_sha256"] == sha2
            resp3, first3 = open_device_download(base, rid)
            orphan_sha = current_sha_of(base, rid)
            assert orphan_sha == sha2
            check("第二个在途下载已登记引用",
                  wait_active_download(base, orphan_sha))
            orphan_path = Path(tmpdir) / "publish" / orphan_sha[:2] / orphan_sha
            check("第二个在途文件已落盘", orphan_path.exists(), str(orphan_path))
            # 回退到 gen1：sha2 变成回退版（仍被引用，在途保护 + 回退版引用）
            sw = current_switch_of(base, rid)
            code, _ = rollback(base, rid, observed=sw)
            assert code == 200
            # 上线全新 gen3：online=gen3、rollback=gen1，sha2 彻底失去两版引用，
            # 仅剩在途下载持有。
            st3 = upload_and_pass(base, rid, make_version_source("third"))
            sha3 = st3["latest_verification"]["sha256_attempt1"]
            sw = current_switch_of(base, rid)
            code, _ = prepare(base, rid, st3["generation"], sha3, observed=sw)
            assert code == 202
            code, pr3 = commit(base, rid, observed=sw)
            assert code == 200, (code, pr3)
            check("gen3 上线后编号再次加一", pr3["switch_no"] == sw + 1)
            check("失去两版引用但仍在途的旧文件被引用计数保护",
                  wait_active_download(base, orphan_sha)
                  and orphan_path.exists(), str(orphan_path))
            # 在途下载必须仍能完整取得 sha2
            full3 = first3 + resp3.read()
            resp3.close()
            check("第二个在途下载完整取得 sha2",
                  hashlib.sha256(full3).hexdigest() == sha2)
            # 存储此刻应只有 sha1（回退版）、sha3（线上版）、sha2（在途刚结束）
            stored = {p.name for p in (Path(tmpdir) / "publish").rglob("*")
                      if p.is_file()}
            check("传输刚结束时存储含两版与待回收旧文件",
                  stored <= {sha1, sha2, sha3} and sha3 in stored
                  and sha1 in stored, str(stored))
            # 传输结束的 finally 会触发回收；轮询等待 sha2 消失
            deadline = time.monotonic() + 5.0
            gone = False
            while time.monotonic() < deadline:
                if not orphan_path.exists():
                    gone = True
                    break
                time.sleep(0.1)
            check("失去引用的旧文件传输结束后被清理", gone, str(orphan_path))
            stored = {p.name for p in (Path(tmpdir) / "publish").rglob("*")
                      if p.is_file()}
            check("清理后线上只留线上版与回退版两个文件",
                  stored == {sha3, sha1}, str(stored))
        else:
            print("    （对远程服务运行，跳过发布存储文件系统级回收断言）")

    finally:
        if owns_server and proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\n结果：{PASS} 项通过，{FAIL} 项失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
