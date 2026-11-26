"""分片功能端到端冒烟：对运行中的服务演示“分片 -> JSON 方案 -> 下载 ZIP”，
并覆盖局部切缝与无解稿件。

用法：python scripts/smoke_split.py [base_url]
"""
from __future__ import annotations

import io
import sys
import zipfile

import httpx
from PIL import Image

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def check(cond, msg):
    print(("  OK  " if cond else " FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def ready_manuscript(c: httpx.Client, w: int, h: int, rects, name: str):
    r = c.post("/manuscripts", json={"name": name, "width": w, "height": h})
    check(r.status_code == 201, f"建稿 {name} {w}x{h} -> 201")
    mid = r.json()["id"]
    r = c.post(f"/manuscripts/{mid}/revisions", json={"rectangles": rects})
    check(r.status_code == 201, "提交整稿 -> 201")
    versions = {p["color"]: p["new_version"] for p in r.json()["plates"]}
    for color in ("red", "black"):
        r = c.post(f"/manuscripts/{mid}/plates/{color}/sign",
                   json={"version": versions[color], "inspector": "冒烟师傅"})
        check(r.status_code == 201, f"{color} 签 v{versions[color]}")
    return mid


def main():
    c = httpx.Client(base_url=BASE, timeout=15)

    print("== 0. 健康检查 / OpenAPI 含分片接口 ==")
    check(c.get("/health").status_code == 200, "GET /health")
    spec = c.get("/openapi.json").json()
    check("/manuscripts/{manuscript_id}/split" in spec["paths"],
          "OpenAPI 中存在 POST /manuscripts/{id}/split")
    check("/manuscripts/{manuscript_id}/splits/{split_id}/download" in spec["paths"],
          "OpenAPI 中存在分片下载路径")

    print("== 1. 局部切缝稿：同一 x 坐标在不同片区一挡一通 ==")
    mid = ready_manuscript(c, 8, 8, [
        {"color": "red", "x": 0, "y": 0, "w": 3, "h": 2},
        {"color": "black", "x": 5, "y": 0, "w": 3, "h": 2},
        {"color": "red", "x": 4, "y": 2, "w": 1, "h": 1},
        {"color": "black", "x": 0, "y": 5, "w": 4, "h": 2},
        {"color": "red", "x": 5, "y": 5, "w": 3, "h": 2},
    ], "局部切缝演示稿")

    r = c.post(f"/manuscripts/{mid}/split", json={
        "max_width": 4, "max_height": 4,
        "vertical_cuts": [3, 4], "horizontal_cuts": [4],
    })
    check(r.status_code == 200, f"POST /split -> 200（实际 {r.status_code}）")
    plan = r.json()
    check(plan["feasible"], f"有可行方案：{plan.get('reason')}")
    check(plan["piece_count"] == 4 and plan["cut_count"] == 3,
          f"最优为 4 片 3 刀（实际 {plan['piece_count']} 片 {plan['cut_count']} 刀）")
    seq = [(x["orientation"], x["seam"]) for x in plan["cuts"]]
    check(seq == [("horizontal", 4), ("vertical", 3), ("vertical", 4)],
          f"下刀顺序/局部用缝正确：{seq}")
    for cut in plan["cuts"]:
        print(f"    第{cut['order']}刀 {cut['orientation']} seam={cut['seam']} "
              f"target={cut['piece']['x']},{cut['piece']['y']} "
              f"{cut['piece']['width']}x{cut['piece']['height']}")
    for p in plan["pieces"]:
        print(f"    {p['piece_id']} 原点({p['x']},{p['y']}) "
              f"{p['width']}x{p['height']} 红{p['red_cells']}/黑{p['black_cells']}")
        check(p["width"] <= 4 and p["height"] <= 4, "成品不超上限")

    print("== 2. 下载 ZIP 并核对 PNG 尺寸/数量 ==")
    r = c.get(plan["download_url"])
    check(r.status_code == 200 and r.headers["content-type"] == "application/zip",
          "GET download_url -> ZIP")
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    pngs = [n for n in zf.namelist() if n.endswith(".png")]
    check(len(pngs) == 8, f"4 片 x 红黑 = 8 张 PNG（实际 {len(pngs)}）")
    for p in plan["pieces"]:
        for color in ("red", "black"):
            entry = [n for n in pngs if n.endswith(p[f"file_{color}"].split("/")[-1])]
            check(bool(entry), f"ZIP 含 {p['piece_id']} {color} 图")
            if entry:
                img = Image.open(io.BytesIO(zf.read(entry[0])))
                check(img.size == (p["width"], p["height"]),
                      f"{p['piece_id']} {color} PNG 尺寸 {img.size}==片尺寸")
    manifest = [n for n in zf.namelist() if n.endswith("manifest.txt")][0]
    text = zf.read(manifest).decode("utf-8")
    check("红版 v1" in text and "黑版 v1" in text, "清单标明所用版号 v1")
    check("下刀顺序" in text and "原稿坐标" in text, "清单含下刀顺序与成品原稿坐标")
    print("    ZIP 条目：")
    for n in zf.namelist():
        print("      " + n)

    print("== 3. ?download=true 一步取 ZIP ==")
    r = c.post(f"/manuscripts/{mid}/split?download=true", json={
        "max_width": 4, "max_height": 4,
        "vertical_cuts": [3, 4], "horizontal_cuts": [4],
    })
    check(r.status_code == 200 and r.headers["content-type"] == "application/zip",
          "直接下载成功")

    print("== 4. 无解稿件：实心宽条挡住全部候选竖缝 ==")
    bad = ready_manuscript(c, 10, 4, [
        {"color": "black", "x": 0, "y": 1, "w": 10, "h": 2},
    ], "无解演示稿")
    payload = {"max_width": 4, "max_height": 4, "vertical_cuts": [3, 6]}
    r = c.post(f"/manuscripts/{bad}/split", json=payload)
    check(r.status_code == 200, "JSON 方式仍回 200，body.feasible=false")
    body = r.json()
    check(body["feasible"] is False and bool(body["reason"]), "给出无解原因")
    print("    无解原因：" + body["reason"])
    r = c.post(f"/manuscripts/{bad}/split?download=true", json=payload)
    check(r.status_code == 422 and "黑" in r.json()["detail"],
          "要 ZIP 时以 422 + 中文原因拒绝")

    print("== 5. 未签齐不能分片 ==")
    r = c.post("/manuscripts", json={"name": "未签稿", "width": 4, "height": 4})
    raw = r.json()["id"]
    c.post(f"/manuscripts/{raw}/revisions", json={"rectangles": []})
    r = c.post(f"/manuscripts/{raw}/split", json={"max_width": 2, "max_height": 2})
    check(r.status_code == 409, f"未签齐 -> 409（实际 {r.status_code}）")

    print("\n分片冒烟全部通过 ✅")


if __name__ == "__main__":
    main()
