"""丝印工坊 FastAPI 出片服务。

业务规则：
- 每单画布固定尺寸，每边最多 512 格。
- 整稿按从底到顶提交红黑矩形；重叠格归上层，空白不印；跨色遮挡按全局图层处理。
- 改稿只给“可印格集合”发生变化的色版换新编号并清签样；改回旧图样同样发新号。
- 签样只认该色当前编号；两色都签齐当前编号后才能打包下载两张色版。
- 改稿在单事务内完成，失败回滚，原校样和签样照常可用。
"""
from __future__ import annotations

import io
import json
import zipfile
from contextlib import asynccontextmanager, closing

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response

from . import config, imaging, splitting
from .database import connect, init_db, transaction
from .schemas import (
    ManuscriptIn,
    ManuscriptOut,
    PlateOut,
    RevisionIn,
    RevisionOut,
    RevisionResultPlate,
    SignIn,
    SplitRequest,
    SplitResultOut,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="丝印工坊出片服务",
    version="1.0.0",
    description=(
        "红黑两色丝网印刷出片：整稿提交、按可印格变化换号、签样校验、两色签齐打包。\n\n"
        "在本页（/docs）可直接演示全部接口。"
    ),
    lifespan=lifespan,
)


# ---------------------------------------------------------------- 工具函数

def _get_manuscript(conn, manuscript_id: int) -> dict:
    row = conn.execute(
        "SELECT id, name, width, height, created_at FROM manuscripts WHERE id = ?",
        (manuscript_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="稿件不存在")
    return dict(row)


def _get_plate(conn, manuscript_id: int, color: str) -> dict:
    row = conn.execute(
        "SELECT manuscript_id, color, version, bitmap FROM plates "
        "WHERE manuscript_id = ? AND color = ?",
        (manuscript_id, color),
    ).fetchone()
    if row is None or row["bitmap"] is None or row["version"] == 0:
        raise HTTPException(status_code=409, detail="该色版尚未出片，请先提交整稿")
    return dict(row)


def _validate_color(color: str) -> str:
    if color not in config.COLORS:
        raise HTTPException(status_code=422, detail="color 只能是 red 或 black")
    return color


def _plate_view(conn, manuscript_id: int, color: str) -> PlateOut:
    row = conn.execute(
        "SELECT p.color, p.version, p.bitmap, s.version AS signed_version, "
        "s.inspector, s.signed_at "
        "FROM plates p LEFT JOIN signatures s "
        "ON s.manuscript_id = p.manuscript_id AND s.color = p.color "
        "WHERE p.manuscript_id = ? AND p.color = ?",
        (manuscript_id, color),
    ).fetchone()
    if row is None:
        # 尚未出片时给出占位视图
        return PlateOut(
            color=color, version=0, printable_cells=0,
            signed=False, signed_version=None, inspector=None, signed_at=None,
        )
    d = dict(row)
    signed = d["signed_version"] is not None and d["signed_version"] == d["version"]
    return PlateOut(
        color=d["color"],
        version=d["version"],
        printable_cells=imaging.printable_count(d["bitmap"]) if d["bitmap"] else 0,
        signed=signed,
        signed_version=d["signed_version"] if signed else None,
        inspector=d["inspector"] if signed else None,
        signed_at=d["signed_at"] if signed else None,
    )


# ---------------------------------------------------------------- 基础端点

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------- 稿件

@app.post("/manuscripts", status_code=201, tags=["稿件"])
def create_manuscript(body: ManuscriptIn):
    with closing(connect()) as conn, transaction(conn):
        cur = conn.execute(
            "INSERT INTO manuscripts (name, width, height) VALUES (?, ?, ?)",
            (body.name, body.width, body.height),
        )
        mid = cur.lastrowid
        for color in config.COLORS:
            conn.execute(
                "INSERT INTO plates (manuscript_id, color, version, bitmap) "
                "VALUES (?, ?, 0, NULL)",
                (mid, color),
            )
    return {"id": mid, "name": body.name, "width": body.width, "height": body.height}


@app.get("/manuscripts", tags=["稿件"])
def list_manuscripts():
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT m.id, m.name, m.width, m.height, m.created_at, "
            "(SELECT COALESCE(MAX(seq), 0) FROM revisions r WHERE r.manuscript_id = m.id) AS current_revision_seq "
            "FROM manuscripts m ORDER BY m.id"
        ).fetchall()
        return [dict(r) for r in rows]


@app.get("/manuscripts/{manuscript_id}", response_model=ManuscriptOut, tags=["稿件"])
def get_manuscript(manuscript_id: int):
    with closing(connect()) as conn:
        m = _get_manuscript(conn, manuscript_id)
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS s FROM revisions WHERE manuscript_id = ?",
            (manuscript_id,),
        ).fetchone()["s"]
        plates = [_plate_view(conn, manuscript_id, c) for c in config.COLORS]
        return ManuscriptOut(
            id=m["id"], name=m["name"], width=m["width"], height=m["height"],
            created_at=m["created_at"], current_revision_seq=seq, plates=plates,
        )


# ---------------------------------------------------------------- 整稿 / 改稿

@app.post("/manuscripts/{manuscript_id}/revisions", response_model=RevisionOut,
          status_code=201, tags=["整稿/改稿"])
def submit_revision(manuscript_id: int, body: RevisionIn):
    with closing(connect()) as conn, transaction(conn):
        m = _get_manuscript(conn, manuscript_id)
        width, height = m["width"], m["height"]

        # 输入校验：任何矩形越界整个提交失败并回滚，旧校样与签样不受影响
        rects = []
        for i, r in enumerate(body.rectangles):
            if r.x + r.w > width or r.y + r.h > height:
                raise HTTPException(
                    status_code=422,
                    detail=(f"第 {i} 个矩形越界：画布 {width}x{height}，"
                            f"矩形 ({r.x},{r.y}) {r.w}x{r.h}"),
                )
            rects.append(r.model_dump())

        seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM revisions "
            "WHERE manuscript_id = ?",
            (manuscript_id,),
        ).fetchone()
        next_seq = seq_row["next_seq"]

        rev_cur = conn.execute(
            "INSERT INTO revisions (manuscript_id, seq, note) VALUES (?, ?, ?)",
            (manuscript_id, next_seq, body.note),
        )
        revision_id = rev_cur.lastrowid
        for layer, r in enumerate(rects):
            conn.execute(
                "INSERT INTO rectangles (revision_id, color, layer, x, y, w, h) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (revision_id, r["color"], layer, r["x"], r["y"], r["w"], r["h"]),
            )

        # 全局图层栅格化：红黑矩形按同一从底到顶序列处理遮挡
        bitmaps = imaging.rasterize(width, height, rects)

        results = []
        for color in config.COLORS:
            new_bitmap = bitmaps[color]
            old = conn.execute(
                "SELECT version, bitmap FROM plates WHERE manuscript_id = ? AND color = ?",
                (manuscript_id, color),
            ).fetchone()
            old_version, old_bitmap = old["version"], old["bitmap"]
            # 只按可印格集合比较；改回旧图样位图相同，但版本仍递增 -> 发新号
            changed = old_bitmap != new_bitmap
            new_version = old_version + 1 if changed else old_version
            conn.execute(
                "UPDATE plates SET version = ?, bitmap = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE manuscript_id = ? AND color = ?",
                (new_version, new_bitmap, manuscript_id, color),
            )
            signed_cleared = False
            if changed:
                cur = conn.execute(
                    "DELETE FROM signatures WHERE manuscript_id = ? AND color = ?",
                    (manuscript_id, color),
                )
                signed_cleared = cur.rowcount > 0
            results.append(RevisionResultPlate(
                color=color,
                old_version=old_version,
                new_version=new_version,
                changed=changed,
                signed_cleared=signed_cleared,
                printable_cells=imaging.printable_count(new_bitmap),
            ))

        return RevisionOut(
            manuscript_id=manuscript_id,
            revision_id=revision_id,
            seq=next_seq,
            plates=results,
        )


# ---------------------------------------------------------------- 校样

@app.get("/manuscripts/{manuscript_id}/plates/{color}/proof", tags=["校样"])
def get_proof(manuscript_id: int, color: str,
              scale: int = Query(1, ge=1, le=16, description="每格放大倍数")):
    _validate_color(color)
    with closing(connect()) as conn:
        _get_manuscript(conn, manuscript_id)
        plate = _get_plate(conn, manuscript_id, color)
        m = conn.execute(
            "SELECT width, height FROM manuscripts WHERE id = ?",
            (manuscript_id,),
        ).fetchone()
        png = imaging.render_png(plate["bitmap"], m["width"], m["height"], scale)
        return Response(
            content=png,
            media_type="image/png",
            headers={
                "Content-Disposition": (
                    f'inline; filename="m{manuscript_id}_{color}_v{plate["version"]}.png"'
                ),
                "X-Plate-Color": color,
                "X-Plate-Version": str(plate["version"]),
            },
        )


# ---------------------------------------------------------------- 签样

@app.post("/manuscripts/{manuscript_id}/plates/{color}/sign",
          status_code=201, tags=["签样"])
def sign_plate(manuscript_id: int, color: str, body: SignIn):
    _validate_color(color)
    with closing(connect()) as conn, transaction(conn):
        _get_manuscript(conn, manuscript_id)
        plate = _get_plate(conn, manuscript_id, color)
        current_version = plate["version"]
        if body.version != current_version:
            raise HTTPException(
                status_code=409,
                detail=(f"编号不匹配：当前 {color} 版编号为 {current_version}，"
                        f"提交的是 {body.version}；迟到签样拒收，请核对最新校样"),
            )
        # 同色重复签当前编号视为更新签样人
        conn.execute(
            "INSERT INTO signatures (manuscript_id, color, version, inspector) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(manuscript_id, color) DO UPDATE SET "
            "version = excluded.version, inspector = excluded.inspector, "
            "signed_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')",
            (manuscript_id, color, current_version, body.inspector),
        )
        return {
            "manuscript_id": manuscript_id,
            "color": color,
            "version": current_version,
            "inspector": body.inspector,
            "status": "signed",
        }


# ---------------------------------------------------------------- 打包

@app.get("/manuscripts/{manuscript_id}/package", tags=["打包下载"])
def download_package(manuscript_id: int):
    with closing(connect()) as conn:
        m = _get_manuscript(conn, manuscript_id)
        missing = []
        plate_data = []
        for color in config.COLORS:
            plate = _get_plate(conn, manuscript_id, color)
            sig = conn.execute(
                "SELECT version FROM signatures WHERE manuscript_id = ? AND color = ?",
                (manuscript_id, color),
            ).fetchone()
            if sig is None or sig["version"] != plate["version"]:
                missing.append(color)
                continue
            plate_data.append((color, plate))
        if missing:
            raise HTTPException(
                status_code=409,
                detail=f"以下色版未签齐当前编号，禁止打包：{', '.join(missing)}",
            )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for color, plate in plate_data:
                png = imaging.render_png(
                    plate["bitmap"], m["width"], m["height"], scale=1
                )
                zf.writestr(
                    f"manuscript_{manuscript_id}/{color}_v{plate['version']}.png", png
                )
            manifest = (
                f"manuscript_id={manuscript_id}\nname={m['name']}\n"
                f"canvas={m['width']}x{m['height']}\n"
                + "\n".join(
                    f"{c}_version={p['version']}" for c, p in plate_data
                )
                + "\n"
            )
            zf.writestr(f"manuscript_{manuscript_id}/manifest.txt", manifest)
        payload = buf.getvalue()
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="manuscript_{manuscript_id}_package.zip"'
                )
            },
        )


# ---------------------------------------------------------------- 分片

def _signed_current_pair(conn, manuscript_id: int):
    """取同一时刻已签齐当前编号的红黑两张色版。

    与 /package 同一前置条件：任一色未出片或未签当前编号都拒绝。
    返回 (manuscript_row, {"red": plate_row, "black": plate_row})。
    """
    m = _get_manuscript(conn, manuscript_id)
    pair: dict[str, dict] = {}
    missing: list[str] = []
    for color in config.COLORS:
        plate = _get_plate(conn, manuscript_id, color)
        sig = conn.execute(
            "SELECT version FROM signatures WHERE manuscript_id = ? AND color = ?",
            (manuscript_id, color),
        ).fetchone()
        if sig is None or sig["version"] != plate["version"]:
            missing.append(f"{config.COLOR_LABELS[color]}当前 v{plate['version']}")
        else:
            pair[color] = dict(plate)
    if missing:
        raise HTTPException(
            status_code=409,
            detail=(
                "分片须以同一时刻已签齐的两张当前色版为准，以下色版尚未签齐当前编号："
                f"{'、'.join(missing)}。请先按最新校样编号签样后再分片。"
            ),
        )
    return m, pair


def _parse_query_cuts(values) -> list[int]:
    """允许 query 传重复参数或逗号分隔的坐标。"""
    out: list[int] = []
    for value in values or []:
        for part in str(value).split(","):
            part = part.strip()
            if not part:
                continue
            try:
                out.append(int(part))
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"候选切缝坐标必须是整数格坐标，无法解析：{part!r}",
                ) from exc
    return out


def _piece_png_name(piece: dict, color: str, version: int) -> str:
    return (
        f"pieces/{piece['piece_id']}_x{piece['x0']}_y{piece['y0']}_"
        f"{piece['width']}x{piece['height']}_{color}_v{version}.png"
    )


def _build_split_zip(m: dict, pair: dict, plan: dict) -> bytes:
    """按方案从色版快照渲染每片红/黑 PNG 并打包。"""
    mid = m["id"]
    rv, bv = pair["red"]["version"], pair["black"]["version"]
    red_bm, black_bm = pair["red"]["bitmap"], pair["black"]["bitmap"]
    width, height = m["width"], m["height"]

    meta = {
        "manuscript_id": mid,
        "name": m["name"],
        "width": width,
        "height": height,
        "red_version": rv,
        "black_version": bv,
    }
    top = f"manuscript_{mid}_split"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{top}/manifest.txt", splitting.render_manifest(meta, plan))
        zf.writestr(
            f"{top}/plan.json",
            json.dumps(plan, ensure_ascii=False, indent=2),
        )
        for p in plan["pieces"]:
            red_png = imaging.render_region_png(
                red_bm, width, p["x0"], p["y0"], p["x1"], p["y1"]
            )
            black_png = imaging.render_region_png(
                black_bm, width, p["x0"], p["y0"], p["x1"], p["y1"]
            )
            zf.writestr(f"{top}/{p['file_red']}", red_png)
            zf.writestr(f"{top}/{p['file_black']}", black_png)
    return buf.getvalue()


def _split_response(m: dict, pair: dict, plan: dict, *,
                    split_id=None, download_url=None, zip_filename=None):
    rv, bv = pair["red"]["version"], pair["black"]["version"]
    return SplitResultOut(
        manuscript_id=m["id"],
        name=m["name"],
        red_version=rv,
        black_version=bv,
        plate_versions={"red": rv, "black": bv},
        split_id=split_id,
        download_url=download_url,
        zip_filename=zip_filename,
        **plan,
    )


def _handle_split(*, manuscript_id: int, body: SplitRequest | None,
                  q_max_width, q_max_height, q_vertical, q_horizontal,
                  q_download: bool, q_format: str | None, accept_zip: bool):
    body = body or SplitRequest()

    max_width = body.max_width if body.max_width is not None else q_max_width
    max_height = body.max_height if body.max_height is not None else q_max_height
    if max_width is None or max_height is None:
        raise HTTPException(
            status_code=422,
            detail="必须提供单片最大宽 max_width 与最大高 max_height（正整数，格）。",
        )

    vcuts = list(body.vertical_cuts) + _parse_query_cuts(q_vertical)
    hcuts = list(body.horizontal_cuts) + _parse_query_cuts(q_horizontal)

    fmt = (body.format or q_format or "").strip().lower()
    want_zip = bool(body.download or q_download or fmt == "zip" or accept_zip)

    with closing(connect()) as conn, transaction(conn):
        m, pair = _signed_current_pair(conn, manuscript_id)
        width, height = m["width"], m["height"]

        vcuts = sorted(set(vcuts))
        hcuts = sorted(set(hcuts))
        if len(vcuts) > 12 or len(hcuts) > 12:
            raise HTTPException(
                status_code=422,
                detail=(
                    "候选切缝横竖各不超过 12 条："
                    f"竖缝 {len(vcuts)} 条、横缝 {len(hcuts)} 条（去重后）。"
                ),
            )
        bad_v = [c for c in vcuts if c < 0 or c >= width]
        bad_h = [c for c in hcuts if c < 0 or c >= height]
        if bad_v or bad_h:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"候选切缝坐标越界：竖切列 x 须在 0..{width - 1}，"
                    f"非法 {bad_v}；横切行 y 须在 0..{height - 1}，非法 {bad_h}。"
                ),
            )

        rv, bv = pair["red"]["version"], pair["black"]["version"]
        plan = splitting.plan_split(
            red_bitmap=pair["red"]["bitmap"],
            black_bitmap=pair["black"]["bitmap"],
            width=width,
            height=height,
            max_width=max_width,
            max_height=max_height,
            vertical_cuts=vcuts,
            horizontal_cuts=hcuts,
        )

        # 无解：JSON 方式回 feasible=false + 原因；ZIP 方式直接 422 + 原因
        if not plan["feasible"]:
            if want_zip:
                raise HTTPException(status_code=422, detail=plan["reason"])
            return _split_response(m, pair, plan)

        # 为成品片确定 ZIP 内文件名（同时写进 JSON / 清单）
        for p in plan["pieces"]:
            p["file_red"] = _piece_png_name(p, "red", rv)
            p["file_black"] = _piece_png_name(p, "black", bv)

        req_json = json.dumps({
            "max_width": max_width,
            "max_height": max_height,
            "vertical_cuts": vcuts,
            "horizontal_cuts": hcuts,
        }, ensure_ascii=False)
        result_json = json.dumps(plan, ensure_ascii=False)
        cur = conn.execute(
            "INSERT INTO split_jobs "
            "(manuscript_id, feasible, max_width, max_height, req_json, result_json, "
            "red_version, black_version, red_bitmap, black_bitmap) "
            "VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (manuscript_id, max_width, max_height, req_json, result_json,
             rv, bv, pair["red"]["bitmap"], pair["black"]["bitmap"]),
        )
        split_id = cur.lastrowid
        download_url = f"/manuscripts/{manuscript_id}/splits/{split_id}/download"
        zip_filename = f"manuscript_{manuscript_id}_split_{split_id}.zip"

        if want_zip:
            payload = _build_split_zip(m, pair, plan)
            return Response(
                content=payload,
                media_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{zip_filename}"',
                    "X-Split-Id": str(split_id),
                    "X-Piece-Count": str(plan["piece_count"]),
                },
            )

        return _split_response(
            m, pair, plan,
            split_id=split_id,
            download_url=download_url,
            zip_filename=zip_filename,
        )


def _split_query_kwargs(max_width, max_height, vertical_cuts, horizontal_cuts,
                        download, format):
    return dict(
        q_max_width=max_width,
        q_max_height=max_height,
        q_vertical=vertical_cuts,
        q_horizontal=horizontal_cuts,
        q_download=download,
        q_format=format,
    )


@app.post(
    "/manuscripts/{manuscript_id}/split",
    response_model=SplitResultOut,
    tags=["分片"],
    summary="计算红黑最优分片方案（默认 JSON；?download=true 直接下载 ZIP）",
    responses={
        200: {
            "description": "分片方案 JSON（feasible=false 时附 reason）；"
                           "download=true 时直接返回 application/zip"
        },
        404: {"description": "稿件不存在"},
        409: {"description": "红黑当前色版未签齐"},
        422: {"description": "参数/候选坐标不合法，或 download 模式下无可行方案"},
    },
)
@app.post(
    "/manuscripts/{manuscript_id}/splits",
    response_model=SplitResultOut,
    include_in_schema=False,
)
def split_manuscript(
    request: Request,
    manuscript_id: int,
    body: SplitRequest | None = Body(default=None),
    download: bool = Query(False, description="true 时直接返回分片 ZIP"),
    format: str | None = Query(None, description="传 zip 等价于 download=true"),
    max_width: int | None = Query(None, ge=1),
    max_height: int | None = Query(None, ge=1),
    vertical_cuts: list[str] | None = Query(None, description="候选竖切列，可重复或逗号分隔，≤12"),
    horizontal_cuts: list[str] | None = Query(None, description="候选横切行，可重复或逗号分隔，≤12"),
):
    accept_zip = "application/zip" in request.headers.get("accept", "").lower()
    return _handle_split(
        manuscript_id=manuscript_id,
        body=body,
        accept_zip=accept_zip,
        **_split_query_kwargs(max_width, max_height, vertical_cuts,
                              horizontal_cuts, download, format),
    )


@app.get(
    "/manuscripts/{manuscript_id}/split",
    response_model=SplitResultOut,
    include_in_schema=False,
)
def split_manuscript_via_get(
    request: Request,
    manuscript_id: int,
    download: bool = Query(False),
    format: str | None = Query(None),
    max_width: int | None = Query(None, ge=1),
    max_height: int | None = Query(None, ge=1),
    vertical_cuts: list[str] | None = Query(None),
    horizontal_cuts: list[str] | None = Query(None),
):
    accept_zip = "application/zip" in request.headers.get("accept", "").lower()
    return _handle_split(
        manuscript_id=manuscript_id,
        body=None,
        accept_zip=accept_zip,
        **_split_query_kwargs(max_width, max_height, vertical_cuts,
                              horizontal_cuts, download, format),
    )


@app.post("/split", response_model=SplitResultOut, include_in_schema=False,
          tags=["分片"])
def split_top_level(
    request: Request,
    body: SplitRequest,
    download: bool = Query(False),
    format: str | None = Query(None),
):
    if body.manuscript_id is None:
        raise HTTPException(status_code=422, detail="body 中必须提供 manuscript_id（稿件号）")
    accept_zip = "application/zip" in request.headers.get("accept", "").lower()
    return _handle_split(
        manuscript_id=body.manuscript_id,
        body=body,
        q_max_width=None,
        q_max_height=None,
        q_vertical=None,
        q_horizontal=None,
        q_download=download,
        q_format=format,
        accept_zip=accept_zip,
    )


@app.post("/manuscripts/{manuscript_id}/split-zip", include_in_schema=False)
@app.post("/manuscripts/{manuscript_id}/split.zip", include_in_schema=False)
def split_manuscript_direct_zip(
    manuscript_id: int,
    body: SplitRequest | None = Body(default=None),
):
    """兼容性别名：调用即直接返回 ZIP（无解时 422 + 原因）。"""
    return _handle_split(
        manuscript_id=manuscript_id,
        body=body,
        q_max_width=None,
        q_max_height=None,
        q_vertical=None,
        q_horizontal=None,
        q_download=True,
        q_format="zip",
        accept_zip=True,
    )


@app.post("/demo/split-fixture", tags=["分片"],
          summary="一键生成已签齐的局部切缝演示稿（8x8），返回稿件号与示例请求体")
def create_split_fixture():
    """供 /docs 一键演示：建稿、栅格化、两色都签 v1。

    图样对应“局部切缝”用例：必须先横切 y=4，再在上片用 x=3、下片用 x=4，
    得 4 个成品片。返回可直接粘到 /split 的请求体。
    """
    rects = [
        {"color": "red", "x": 0, "y": 0, "w": 3, "h": 2},
        {"color": "black", "x": 5, "y": 0, "w": 3, "h": 2},
        {"color": "red", "x": 4, "y": 2, "w": 1, "h": 1},
        {"color": "black", "x": 0, "y": 5, "w": 4, "h": 2},
        {"color": "red", "x": 5, "y": 5, "w": 3, "h": 2},
    ]
    with closing(connect()) as conn, transaction(conn):
        cur = conn.execute(
            "INSERT INTO manuscripts (name, width, height) VALUES (?, ?, ?)",
            ("分片演示-局部切缝", 8, 8),
        )
        mid = cur.lastrowid
        for color in config.COLORS:
            conn.execute(
                "INSERT INTO plates (manuscript_id, color, version, bitmap) "
                "VALUES (?, ?, 0, NULL)",
                (mid, color),
            )
        bitmaps = imaging.rasterize(8, 8, rects)
        for color in config.COLORS:
            conn.execute(
                "UPDATE plates SET version = 1, bitmap = ? WHERE manuscript_id = ? AND color = ?",
                (bitmaps[color], mid, color),
            )
            conn.execute(
                "INSERT INTO signatures (manuscript_id, color, version, inspector) "
                "VALUES (?, ?, 1, ?)",
                (mid, color, "demo"),
            )
    return {
        "manuscript_id": mid,
        "next_step": f"POST /manuscripts/{mid}/split，body 用 split_request 即可",
        "split_url": f"/manuscripts/{mid}/split",
        "split_request": {
            "max_width": 4,
            "max_height": 4,
            "vertical_cuts": [3, 4],
            "horizontal_cuts": [4],
        },
        "expect": "4 个成品片、3 刀；再用响应里的 download_url 下载 ZIP",
    }


def _load_split_job(conn, split_id: int, manuscript_id: int | None = None):
    if manuscript_id is None:
        row = conn.execute(
            "SELECT * FROM split_jobs WHERE id = ?", (split_id,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM split_jobs WHERE id = ? AND manuscript_id = ?",
            (split_id, manuscript_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="分片记录不存在，请重新调用分片接口")
    return dict(row)


def _download_job(split_id: int, manuscript_id: int | None):
    with closing(connect()) as conn:
        row = _load_split_job(conn, split_id, manuscript_id)
        m = _get_manuscript(conn, row["manuscript_id"])
        plan = json.loads(row["result_json"])
        pair = {
            "red": {"version": row["red_version"], "bitmap": row["red_bitmap"]},
            "black": {"version": row["black_version"], "bitmap": row["black_bitmap"]},
        }
        payload = _build_split_zip(m, pair, plan)
        filename = f"manuscript_{row['manuscript_id']}_split_{split_id}.zip"
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Plate-Versions": f"red=v{row['red_version']},black=v{row['black_version']}",
            },
        )


@app.get(
    "/manuscripts/{manuscript_id}/splits/{split_id}/download",
    tags=["分片下载"],
    summary="下载某次分片的 ZIP（清单 + 每片红/黑 PNG）",
    responses={
        200: {
            "description": "分片 ZIP",
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        },
        404: {"description": "分片记录不存在"},
    },
)
def download_manuscript_split(manuscript_id: int, split_id: int):
    return _download_job(split_id, manuscript_id)


@app.get("/splits/{split_id}/download", include_in_schema=False)
def download_split_global(split_id: int):
    return _download_job(split_id, None)
