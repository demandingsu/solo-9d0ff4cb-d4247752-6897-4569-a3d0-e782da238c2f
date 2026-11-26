"""请求/响应模型。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

Color = Literal["red", "black"]


class RectangleIn(BaseModel):
    color: Color
    # 左上角格坐标（0 起算），w/h 为格数，必须为正且不越界
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    w: int = Field(ge=1)
    h: int = Field(ge=1)


class RevisionIn(BaseModel):
    # 按从底到顶排列的红黑矩形；重叠格归数组中靠后的矩形
    rectangles: list[RectangleIn] = Field(default_factory=list)
    note: Optional[str] = None


class ManuscriptIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    width: int = Field(ge=1, le=512)
    height: int = Field(ge=1, le=512)


class SignIn(BaseModel):
    # 客户端必须声明它认可的色版编号；与当前编号不一致即拒绝
    version: int = Field(ge=1)
    inspector: str = Field(min_length=1, max_length=100)


class PlateOut(BaseModel):
    color: Color
    version: int
    printable_cells: int
    signed: bool
    signed_version: Optional[int] = None
    inspector: Optional[str] = None
    signed_at: Optional[str] = None


class RevisionResultPlate(BaseModel):
    color: Color
    old_version: int
    new_version: int
    changed: bool
    signed_cleared: bool
    printable_cells: int


class RevisionOut(BaseModel):
    manuscript_id: int
    revision_id: int
    seq: int
    plates: list[RevisionResultPlate]


class ManuscriptOut(BaseModel):
    id: int
    name: str
    width: int
    height: int
    created_at: str
    current_revision_seq: int
    plates: list[PlateOut]


# ---------------------------------------------------------------- 分片

class SplitRequest(BaseModel):
    """分片参数。

    规范字段为 max_width/max_height/vertical_cuts/horizontal_cuts，
    同时接受常见近义字段名，方便不同调用方直接对接。
    坐标与整稿矩形一致：0 起算的格坐标；竖刀给列 x，横刀给行 y。
    """

    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={
            "example": {
                "max_width": 4,
                "max_height": 4,
                "vertical_cuts": [3, 4],
                "horizontal_cuts": [4],
                "download": False,
            }
        },
    )

    manuscript_id: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("manuscript_id", "id", "manuscriptId", "mid"),
    )

    max_width: Optional[int] = Field(
        default=None, ge=1,
        validation_alias=AliasChoices(
            "max_width", "max_w", "maxWidth", "width_limit", "limit_width",
            "piece_width", "max_piece_width", "piece_w", "width", "mw",
        ),
    )
    max_height: Optional[int] = Field(
        default=None, ge=1,
        validation_alias=AliasChoices(
            "max_height", "max_h", "maxHeight", "height_limit", "limit_height",
            "piece_height", "max_piece_height", "piece_h", "height", "mh",
        ),
    )

    vertical_cuts: list[int] = Field(
        default_factory=list,
        max_length=12,
        validation_alias=AliasChoices(
            "vertical_cuts", "vertical", "vertical_lines", "v_cuts",
            "x_cuts", "columns", "col_cuts", "cols", "xs", "candidate_columns",
        ),
    )
    horizontal_cuts: list[int] = Field(
        default_factory=list,
        max_length=12,
        validation_alias=AliasChoices(
            "horizontal_cuts", "horizontal", "horizontal_lines", "h_cuts",
            "y_cuts", "rows", "row_cuts", "ys", "candidate_rows",
        ),
    )

    # 为 true 时 POST 直接回 ZIP，而不是 JSON 方案
    download: bool = Field(
        default=False,
        validation_alias=AliasChoices("download", "as_zip", "zip", "direct_download"),
    )
    format: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("format", "response_format"),
    )


class SplitRect(BaseModel):
    x: int
    y: int
    x0: int
    y0: int
    x1: int
    y1: int
    width: int
    height: int
    w: int
    h: int


class SplitChildRect(SplitRect):
    node_id: str
    empty: bool
    discarded: bool


class SplitCutOut(BaseModel):
    order: int
    node_id: str
    orientation: str
    axis: str
    seam: int
    coordinate: int
    piece: SplitRect
    child_a: SplitChildRect
    child_b: SplitChildRect


class SplitPieceOut(BaseModel):
    piece_no: int
    piece_id: str
    node_id: str
    x: int
    y: int
    x0: int
    y0: int
    x1: int
    y1: int
    width: int
    height: int
    w: int
    h: int
    empty: bool = False
    red_cells: int
    black_cells: int
    file_red: Optional[str] = None
    file_black: Optional[str] = None


class SplitResultOut(BaseModel):
    feasible: bool
    manuscript_id: int
    name: Optional[str] = None
    empty_manuscript: bool = False
    reason: Optional[str] = None
    message: Optional[str] = None
    note: Optional[str] = None
    blockers: list[str] = Field(default_factory=list)

    max_width: int
    max_height: int
    vertical_candidates: list[int]
    horizontal_candidates: list[int]

    piece_count: int = 0
    cut_count: int = 0
    cuts: list[SplitCutOut] = Field(default_factory=list)
    pieces: list[SplitPieceOut] = Field(default_factory=list)

    red_version: Optional[int] = None
    black_version: Optional[int] = None
    plate_versions: Optional[dict] = None

    split_id: Optional[int] = None
    download_url: Optional[str] = None
    zip_filename: Optional[str] = None
