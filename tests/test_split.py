"""分片功能自测。

重点覆盖任务点名的两类场景：
- 局部切缝：同一条候选切线在某片区被图文挡住、在另一片区空白可用，
  算法必须按“当前片范围内两色皆空白”判定，而不能要求全局空白。
- 无解稿件：实心宽条挡住全部候选缝等，接口必须给出原因，ZIP 方式返回 422。

另覆盖：最少片数最优、相同片数取最少刀、全空边料丢弃、成品坐标/PNG 尺寸与
像素、ZIP 清单与版号快照、签齐前置、参数与候选数量校验。
"""
from __future__ import annotations

import io
import json
import zipfile

from PIL import Image


# --------------------------------------------------------------- 辅助

def _create(client, w=8, h=8, name="分片测试稿"):
    r = client.post("/manuscripts", json={"name": name, "width": w, "height": h})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _revision_versions(client, mid, rects):
    r = client.post(f"/manuscripts/{mid}/revisions", json={"rectangles": rects})
    assert r.status_code == 201, r.text
    return {p["color"]: p["new_version"] for p in r.json()["plates"]}


def _sign_both(client, mid, versions, inspector="晒版师傅"):
    for color in ("red", "black"):
        r = client.post(
            f"/manuscripts/{mid}/plates/{color}/sign",
            json={"version": versions[color], "inspector": inspector},
        )
        assert r.status_code == 201, r.text


def _ready(client, w, h, rects):
    mid = _create(client, w=w, h=h)
    versions = _revision_versions(client, mid, rects)
    _sign_both(client, mid, versions)
    return mid, versions


def _split(client, mid, payload=None, **params):
    return client.post(f"/manuscripts/{mid}/split", json=payload or {}, params=params)


def _zip_png_sizes(zf):
    out = {}
    for name in zf.namelist():
        if name.endswith(".png"):
            img = Image.open(io.BytesIO(zf.read(name)))
            out[name] = img.size
    return out


# --------------------------------------------------------------- 1. 基础竖切 + ZIP

def test_basic_vertical_split_and_zip(client):
    mid, ver = _ready(client, 8, 4, [
        {"color": "red", "x": 0, "y": 0, "w": 2, "h": 2},
        {"color": "black", "x": 5, "y": 0, "w": 2, "h": 2},
    ])
    r = _split(client, mid, {
        "max_width": 4, "max_height": 4, "vertical_cuts": [4],
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["feasible"] is True
    assert data["piece_count"] == 2 and data["cut_count"] == 1
    assert data["red_version"] == ver["red"] == 1
    assert data["black_version"] == ver["black"] == 1
    assert data["plate_versions"] == {"red": 1, "black": 1}
    assert data["split_id"] and data["download_url"]

    cut = data["cuts"][0]
    assert cut["order"] == 1 and cut["orientation"] == "vertical"
    assert cut["seam"] == 4 and cut["axis"] == "x"
    assert (cut["piece"]["x0"], cut["piece"]["x1"]) == (0, 8)
    assert (cut["child_a"]["x0"], cut["child_a"]["x1"]) == (0, 4)
    assert (cut["child_b"]["x0"], cut["child_b"]["x1"]) == (5, 8)

    p1, p2 = data["pieces"]
    assert (p1["x"], p1["y"], p1["width"], p1["height"]) == (0, 0, 4, 4)
    assert (p2["x"], p2["y"], p2["width"], p2["height"]) == (5, 0, 3, 4)
    assert p1["red_cells"] == 4 and p1["black_cells"] == 0
    assert p2["black_cells"] == 4 and p2["red_cells"] == 0
    assert p1["file_red"].endswith("_red_v1.png")

    # JSON 给的下载地址可取 ZIP
    d = client.get(data["download_url"])
    assert d.status_code == 200, d.text
    assert d.headers["content-type"] == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(d.content))
    pngs = [n for n in zf.namelist() if n.endswith(".png")]
    assert len(pngs) == 4  # 两片 x 红黑
    sizes = _zip_png_sizes(zf)
    # 每张 PNG 都必须与该片尺寸一致
    for p in data["pieces"]:
        assert sizes[[n for n in pngs if n.endswith(p["file_red"].split("/")[-1])][0]] \
            == (p["width"], p["height"])
    assert any(n.endswith("manifest.txt") for n in zf.namelist())
    plan = json.loads(zf.read([n for n in zf.namelist() if n.endswith("plan.json")][0]))
    assert plan["piece_count"] == 2
    manifest = zf.read([n for n in zf.namelist() if n.endswith("manifest.txt")][0]).decode("utf-8")
    assert "红版 v1" in manifest and "黑版 v1" in manifest
    assert "第 1 刀" in manifest and "x=4" in manifest
    assert "P01" in manifest and "原稿坐标" in manifest

    # ?download=true 一步直接回 ZIP
    rz = _split(client, mid, {
        "max_width": 4, "max_height": 4, "vertical_cuts": [4], "download": True,
    })
    assert rz.status_code == 200
    assert rz.headers["content-type"] == "application/zip"


# --------------------------------------------------------------- 2. 局部切缝（关键）

def test_local_seam_only_legal_inside_subpiece(client):
    """x=3 仅上半段空白、下半段被挡；x=4 相反。必须先横切再各自局部竖切。"""
    mid, _ = _ready(client, 8, 8, [
        # 上半：左红块 cols0-2，右黑块 cols5-7，另在 (4,2) 点一格红挡住 x=4
        {"color": "red", "x": 0, "y": 0, "w": 3, "h": 2},
        {"color": "black", "x": 5, "y": 0, "w": 3, "h": 2},
        {"color": "red", "x": 4, "y": 2, "w": 1, "h": 1},
        # 下半：黑块 cols0-3（挡住 x=3），红块 cols5-7；x=4 留空
        {"color": "black", "x": 0, "y": 5, "w": 4, "h": 2},
        {"color": "red", "x": 5, "y": 5, "w": 3, "h": 2},
    ])
    r = _split(client, mid, {
        "max_width": 4, "max_height": 4,
        "vertical_cuts": [3, 4], "horizontal_cuts": [4],
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["feasible"] is True, data.get("reason")

    # 唯一最优：横 y4 + 上片 x3 + 下片 x4 => 4 成品片、3 刀
    assert data["piece_count"] == 4
    assert data["cut_count"] == 3
    seq = [(c["order"], c["orientation"], c["seam"],
            c["piece"]["y0"], c["piece"]["y1"]) for c in data["cuts"]]
    assert seq == [
        (1, "horizontal", 4, 0, 8),
        (2, "vertical", 3, 0, 4),    # 仅上片用 x=3
        (3, "vertical", 4, 5, 8),    # 仅下片用 x=4（注意 y0=5，横缝第 4 行已去掉）
    ]
    rects = [(p["x"], p["y"], p["width"], p["height"]) for p in data["pieces"]]
    assert rects == [
        (0, 0, 3, 4),
        (4, 0, 4, 4),
        (0, 5, 4, 3),
        (5, 5, 3, 3),
    ]
    # 每片都不超上限
    for x, y, w, h in rects:
        assert w <= 4 and h <= 4

    # ZIP 中 4 片 x 2 色 = 8 张 PNG，尺寸逐一对应
    d = client.get(data["download_url"])
    zf = zipfile.ZipFile(io.BytesIO(d.content))
    pngs = [n for n in zf.namelist() if n.endswith(".png")]
    assert len(pngs) == 8
    sizes = _zip_png_sizes(zf)
    for p in data["pieces"]:
        base = p["file_red"].split("/")[-1]
        match = [n for n in pngs if n.endswith(base)]
        assert sizes[match[0]] == (p["width"], p["height"])


# --------------------------------------------------------------- 3. 无解：实心宽条

def test_unsolvable_solid_bar_explains_reason(client):
    mid, _ = _ready(client, 10, 4, [
        {"color": "black", "x": 0, "y": 1, "w": 10, "h": 2},
    ])
    payload = {"max_width": 4, "max_height": 4, "vertical_cuts": [3, 6]}

    # JSON 方式：200 + feasible=false + 中文原因
    r = _split(client, mid, payload)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["feasible"] is False
    assert data["piece_count"] == 0 and data["download_url"] is None
    reason = data["reason"]
    assert reason and "无法" in reason
    assert ("x=3" in reason or "x=6" in reason)
    assert "黑" in reason  # 指出挡刀的是黑版
    assert data["blockers"]

    # 要 ZIP 时：422 且 detail 说明原因
    rz = _split(client, mid, {**payload, "download": True})
    assert rz.status_code == 422
    detail = rz.json()["detail"]
    assert "x=" in detail and "黑" in detail


def test_unsolvable_without_any_candidate(client):
    mid, _ = _ready(client, 6, 6, [
        {"color": "red", "x": 0, "y": 0, "w": 6, "h": 6},
    ])
    r = _split(client, mid, {"max_width": 2, "max_height": 2})
    assert r.status_code == 200
    data = r.json()
    assert data["feasible"] is False
    assert "没有任何经过该片区的候选" in data["reason"]


def test_unsolvable_spacing_drills_to_deep_piece(client):
    # 唯一空白缝 x=4；切开后左片仍宽 4>3 且片内再无候选缝
    mid, _ = _ready(client, 12, 1, [
        {"color": "black", "x": 0, "y": 0, "w": 4, "h": 1},
        {"color": "black", "x": 5, "y": 0, "w": 7, "h": 1},
    ])
    r = _split(client, mid, {
        "max_width": 3, "max_height": 1, "vertical_cuts": [4],
    })
    data = r.json()
    assert data["feasible"] is False
    # 诊断下钻到切后仍超宽的左片 [0,4)，而不是只停在原稿
    assert "x[0,4)" in data["reason"]
    assert "没有任何经过该片区的候选" in data["reason"]


# --------------------------------------------------------------- 4. 全空边料丢弃

def test_empty_offcut_is_discarded(client):
    mid, _ = _ready(client, 6, 2, [
        {"color": "red", "x": 4, "y": 0, "w": 2, "h": 2},
    ])
    r = _split(client, mid, {
        "max_width": 2, "max_height": 2, "vertical_cuts": [3],
    })
    data = r.json()
    assert data["feasible"] is True
    assert data["piece_count"] == 1 and data["cut_count"] == 1
    cut = data["cuts"][0]
    assert cut["child_a"]["empty"] is True
    assert cut["child_a"]["discarded"] is True
    assert cut["child_b"]["empty"] is False
    p = data["pieces"][0]
    assert (p["x"], p["y"], p["width"], p["height"]) == (4, 0, 2, 2)
    assert p["red_cells"] == 4


# --------------------------------------------------------------- 5. 已符合上限：零刀

def test_already_fit_no_cut(client):
    mid, _ = _ready(client, 4, 4, [
        {"color": "red", "x": 1, "y": 1, "w": 1, "h": 1},
    ])
    r = _split(client, mid, {"max_width": 8, "max_height": 8})
    data = r.json()
    assert data["feasible"] is True
    assert data["piece_count"] == 1 and data["cut_count"] == 0
    p = data["pieces"][0]
    assert (p["x0"], p["y0"], p["x1"], p["y1"]) == (0, 0, 4, 4)

    d = client.get(data["download_url"])
    zf = zipfile.ZipFile(io.BytesIO(d.content))
    sizes = _zip_png_sizes(zf)
    assert all(size == (4, 4) for size in sizes.values())
    manifest = zf.read([n for n in zf.namelist() if n.endswith("manifest.txt")][0]).decode()
    assert "无需下刀" in manifest


# --------------------------------------------------------------- 6. 最优性 / 相同片数取少刀

def test_min_pieces_then_min_cuts_tiebreak(client):
    mid, _ = _ready(client, 8, 4, [
        {"color": "red", "x": 0, "y": 0, "w": 2, "h": 2},
        {"color": "black", "x": 5, "y": 0, "w": 2, "h": 2},
    ])
    # x=2 与 x=4 都可行；x=4 一刀两片，x=2 路线要两刀，最优应只在 x=4 下一刀
    r = _split(client, mid, {
        "max_width": 4, "max_height": 4, "vertical_cuts": [2, 4],
    })
    data = r.json()
    assert data["piece_count"] == 2
    assert data["cut_count"] == 1
    assert data["cuts"][0]["seam"] == 4


# --------------------------------------------------------------- 7. 签齐前置

def test_split_requires_both_current_signatures(client):
    mid = _create(client)
    ver = _revision_versions(client, mid, [
        {"color": "red", "x": 0, "y": 0, "w": 2, "h": 2},
        {"color": "black", "x": 6, "y": 6, "w": 2, "h": 2},
    ])
    body = {"max_width": 4, "max_height": 4}
    assert _split(client, mid, body).status_code == 409
    assert client.post(f"/manuscripts/{mid}/plates/red/sign",
                       json={"version": ver["red"], "inspector": "甲"}).status_code == 201
    assert _split(client, mid, body).status_code == 409  # 黑未签
    assert client.post(f"/manuscripts/{mid}/plates/black/sign",
                       json={"version": ver["black"], "inspector": "乙"}).status_code == 201
    assert _split(client, mid, body).status_code == 200

    # 从未整稿的稿件：409（尚未出片）
    mid2 = _create(client, w=4, h=4)
    assert _split(client, mid2, {"max_width": 2, "max_height": 2}).status_code == 409


# --------------------------------------------------------------- 8. 参数校验

def test_split_validation(client):
    mid, _ = _ready(client, 8, 8, [])  # v1 空稿且签齐
    # 缺少 max_height
    r = client.post(f"/manuscripts/{mid}/split", json={"max_width": 4})
    assert r.status_code == 422
    # 候选超过 12 条
    r = client.post(f"/manuscripts/{mid}/split", json={
        "max_width": 4, "max_height": 4,
        "vertical_cuts": list(range(13)),
    })
    assert r.status_code == 422
    # 坐标越界
    r = _split(client, mid, {
        "max_width": 4, "max_height": 4, "vertical_cuts": [8],
    })
    assert r.status_code == 422
    assert "0..7" in r.json()["detail"]
    # 稿件不存在
    assert client.post("/manuscripts/9999/split",
                       json={"max_width": 1, "max_height": 1}).status_code == 404


def test_field_aliases_and_query(client):
    mid, _ = _ready(client, 8, 4, [
        {"color": "black", "x": 0, "y": 0, "w": 1, "h": 4},
        {"color": "black", "x": 7, "y": 0, "w": 1, "h": 4},
    ])
    # 近义字段名 max_w/max_h/cols/rows 也应被接受
    r = client.post(f"/manuscripts/{mid}/split", json={
        "max_w": 1, "max_h": 4, "cols": [1, 2, 3, 4, 5, 6],
    })
    assert r.status_code == 200, r.text
    assert r.json()["feasible"] is True

    # query 形式（含逗号分隔）也可用
    r = client.get(
        f"/manuscripts/{mid}/split?max_width=1&max_height=4&vertical_cuts=1,2,3,4,5,6"
    )
    assert r.status_code == 200, r.text
    assert r.json()["piece_count"] == 2  # 只有最左/最右两条有墨，中间全空丢弃


# --------------------------------------------------------------- 9. 全空稿件

def test_empty_manuscript_zero_pieces(client):
    mid, _ = _ready(client, 4, 4, [])
    r = _split(client, mid, {"max_width": 2, "max_height": 2})
    assert r.status_code == 200
    data = r.json()
    assert data["feasible"] is True and data["piece_count"] == 0
    assert "无需分片" in (data["note"] or "")
    d = client.get(data["download_url"])
    zf = zipfile.ZipFile(io.BytesIO(d.content))
    assert not [n for n in zf.namelist() if n.endswith(".png")]
    assert any(n.endswith("plan.json") for n in zf.namelist())


# --------------------------------------------------------------- 10. 快照不可变 + 全局下载别名

def test_download_snapshot_survives_later_revision(client):
    mid, ver = _ready(client, 8, 4, [
        {"color": "red", "x": 0, "y": 0, "w": 2, "h": 2},
        {"color": "black", "x": 5, "y": 0, "w": 2, "h": 2},
    ])
    r = _split(client, mid, {"max_width": 4, "max_height": 4, "vertical_cuts": [4]})
    data = r.json()
    sid = data["split_id"]

    # 改稿使两色升到 v2（不清签旧记录无妨，下载走快照）
    _revision_versions(client, mid, [
        {"color": "red", "x": 6, "y": 0, "w": 2, "h": 2},
        {"color": "black", "x": 0, "y": 0, "w": 2, "h": 2},
    ])

    # 稿件路径与全局别名都能下载，且仍是 v1 快照
    d1 = client.get(data["download_url"])
    d2 = client.get(f"/splits/{sid}/download")
    assert d1.status_code == 200 and d2.status_code == 200
    assert d1.headers["x-plate-versions"] == "red=v1,black=v1"
    zf = zipfile.ZipFile(io.BytesIO(d1.content))
    names = zf.namelist()
    assert any("_red_v1.png" in n for n in names)
    assert not any("_v2.png" in n for n in names)

    # 不属于该稿件的 split id 走稿件路径应 404
    other = _create(client, w=4, h=4)
    assert client.get(f"/manuscripts/{other}/splits/{sid}/download").status_code == 404


def test_piece_png_pixels_equal_proof_crop(client):
    """每片红/黑 PNG 必须与整版校样按原稿坐标裁出的图逐像素一致。"""
    mid, _ = _ready(client, 8, 6, [
        {"color": "red", "x": 1, "y": 1, "w": 2, "h": 2},
        {"color": "black", "x": 5, "y": 3, "w": 2, "h": 2},
    ])
    r = _split(client, mid, {
        "max_width": 4, "max_height": 6, "vertical_cuts": [4],
    })
    data = r.json()
    assert data["feasible"] and data["piece_count"] == 2
    zf = zipfile.ZipFile(io.BytesIO(client.get(data["download_url"]).content))

    for color in ("red", "black"):
        proof = Image.open(io.BytesIO(
            client.get(f"/manuscripts/{mid}/plates/{color}/proof").content
        )).convert("L")
        for p in data["pieces"]:
            fname = p[f"file_{color}"].split("/")[-1]
            entry = [n for n in zf.namelist() if n.endswith(fname)][0]
            piece_img = Image.open(io.BytesIO(zf.read(entry))).convert("L")
            expected = proof.crop((p["x0"], p["y0"], p["x1"], p["y1"]))
            assert piece_img.size == expected.size
            assert list(piece_img.getdata()) == list(expected.getdata())


def test_demo_fixture_and_direct_zip_alias(client):
    r = client.post("/demo/split-fixture")
    assert r.status_code == 200, r.text
    fx = r.json()
    mid = fx["manuscript_id"]
    # 演示稿已两色签齐，直接用它给的请求体分片
    r = client.post(fx["split_url"], json=fx["split_request"])
    assert r.status_code == 200
    assert r.json()["feasible"] is True
    assert r.json()["piece_count"] == 4

    # /split-zip 别名直接回 ZIP
    rz = client.post(f"/manuscripts/{mid}/split-zip", json=fx["split_request"])
    assert rz.status_code == 200
    assert rz.headers["content-type"] == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(rz.content))
    assert len([n for n in zf.namelist() if n.endswith(".png")]) == 8
