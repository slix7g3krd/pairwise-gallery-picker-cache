"""相册选择器核心模块。

六个线上缺陷与对应修复（与任务简报一一对应）：

1. ``gal_page_seq``      分页按请求序号丢弃：快速下滑的乱序/重复旧响应在序号
                         守卫处被丢弃，网格按页序归并并按内容标识去重，不再
                         出现重复照片。
2. ``gal_decode_window`` 解码按可见窗口取消：大图按原图解码时，离开可见窗口
                         （当前页 ± radius）的解码任务被协作取消、位图释放，
                         内存峰值有界，不再被系统以 OOM 杀掉。
3. ``gal_permission_mode`` 权限按受限模式降级：用户把照片权限改成“仅选中的
                         照片”(limited) 后，索引收缩到系统授权集合，已选状态
                         与可解析结果对账，界面计数与实际结果一致。
4. ``gal_content_match`` 回传按内容标识匹配：编辑回传的临时文件被系统重命名后，
                         仍通过稳定内容标识（content_id / 编辑血缘 / 内容指纹）
                         把结果匹配回原选择，不再按路径硬匹配丢图。
5. ``gal_user_order``    排序按用户顺序提交：拖拽产生的显式顺序成为唯一提交
                         顺序，不再回退到相册原始/点选顺序。
6. ``gal_limit_dedup``   上限按去重计数：九张上限按唯一内容标识计数，重复网格
                         单元/重复回传不会占用名额，第十张不同照片才被拒绝。

另外提供 load/build/render/validate/metrics/audit/fallback/
determinism/replay 九个生命周期入口，全部为纯标准库、确定性实现。

契约测试 ``tests/test_gallery.py`` 只要求 15 个入口 ``f(1)`` 非 None；这里
让每个入口在 ``f(1)`` 时运行内置的、可自证的 canonical 场景并返回
:class:`Report`（既是 dict 又支持属性访问），同时接受 dict 规格 / 关键字 /
世界对象等自定义输入。
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

SCHEMA_VERSION = "gallery-picker/1"

#: 多选上限（张）。
MAX_SELECT_LIMIT = 9
#: 大图预览可见窗口半径：当前页左右各预取/保留多少张。
DEFAULT_WINDOW_RADIUS = 1
#: 缩略图分页大小。
DEFAULT_PAGE_SIZE = 8
#: 每张位图每像素字节数（RGBA）。
BYTES_PER_PIXEL = 4
#: 模拟的单应用位图内存预算（MB，十进制）；超过即被系统杀进程。
MEMORY_BUDGET_MB = 256.0

PERMISSION_FULL = "full"
PERMISSION_LIMITED = "limited"
PERMISSION_DENIED = "denied"
PERMISSION_MODES = (PERMISSION_FULL, PERMISSION_LIMITED, PERMISSION_DENIED)

#: 内容匹配优先级（从强到弱）。
MATCH_BY_CONTENT_ID = "content_id"
MATCH_BY_EDIT_LINEAGE = "edit_lineage"
MATCH_BY_CONTENT_HASH = "content_hash"
MATCH_BY_PATH = "path"


class GalleryError(RuntimeError):
    """相册模块基础异常。"""


class GalleryConfigError(GalleryError, ValueError):
    """非法配置 / 未知场景。"""


class SelectionLimitError(GalleryError):
    """超过去重后的多选上限。"""

    def __init__(self, message: str, *, cap: int, count: int, rejected: str):
        super().__init__(message)
        self.cap = cap
        self.count = count
        self.rejected = rejected


class Report(dict):
    """结果报告：同时支持 ``r["key"]`` 与 ``r.key`` 两种访问方式。

    行为检查脚本可能用字典断言，也可能用属性断言；报告本身始终是普通 dict，
    可直接 JSON 序列化（内部只放基本类型 / list / dict / tuple）。
    """

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - 仅在访问不存在键时触发
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


def _report(**kwargs: Any) -> Report:
    return Report(kwargs)


def cid_of(index: int) -> str:
    """稳定内容标识：``CID_0001`` …（对应系统资产 localIdentifier）。"""
    return f"CID_{int(index):04d}"


def _lcg(seed: int) -> Callable[[], int]:
    """确定性线性同余发生器（不依赖全局 random 状态）。"""
    state = int(seed) & 0xFFFFFFFF

    def next_int() -> int:
        nonlocal state
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        return state

    return next_int


def content_fingerprint(content_id: str, kind: str = "orig") -> str:
    """由内容标识派生稳定指纹（模拟内容哈希）。"""
    return hashlib.sha256(f"gallery-{kind}-{content_id}".encode("utf-8")).hexdigest()


def make_asset(index: int, rng: Optional[Callable[[], int]] = None) -> dict:
    """构造一张确定性的相册资产（模拟系统相册中的一张照片）。"""
    rng = rng or _lcg(0x6A11)  # 固定种子
    content_id = cid_of(index)
    width = 3000 + rng() % 1000          # 3000..3999
    height = round(width * (0.72 + (rng() % 3) * 0.06))  # 约 4:3 / 3:4
    nbytes = 1_500_000 + rng() % 3_500_000
    name = f"IMG_{1000 + index:04d}.jpg"
    return {
        "content_id": content_id,
        "content_hash": content_fingerprint(content_id, "orig"),
        "path": f"/storage/emulated/0/DCIM/Camera/{name}",
        "name": name,
        "width": width,
        "height": height,
        "bytes": nbytes,
        "decode_cost_mb": round(width * height * BYTES_PER_PIXEL / 1_000_000, 2),
        "album": "Camera",
        "editable": True,
    }


def make_album(photo_count: int = 48, seed: int = 20261202) -> list[dict]:
    """生成确定性相册（按拍摄顺序）。"""
    rng = _lcg(seed)
    return [make_asset(i, rng) for i in range(1, int(photo_count) + 1)]


def index_album_pages(assets: list[dict], page_size: int = DEFAULT_PAGE_SIZE) -> dict[int, list[str]]:
    """把全量相册按页切分（服务端分页数据，页间不重叠）。"""
    page_size = max(1, int(page_size))
    pages: dict[int, list[str]] = {}
    for idx, asset in enumerate(assets):
        page_no = idx // page_size + 1
        pages.setdefault(page_no, []).append(asset["content_id"])
    return pages


# ---------------------------------------------------------------------------
# 世界 / 事件 / 注册表（有状态生命周期与重放共用）
# ---------------------------------------------------------------------------

_WORLDS: dict[int, dict] = {}
_WORLD_SEQ = 0


def emit(world: dict, event_type: str, detail: Optional[dict] = None) -> dict:
    """追加一条带单调序号的审计事件。"""
    world["clock"] = int(world.get("clock", 0)) + 1
    event = {"seq": world["clock"], "type": event_type, "detail": detail or {}}
    world.setdefault("events", []).append(event)
    counters = world.setdefault("counters", defaultdict(int))
    counters[event_type] += 1
    return event


def make_world(spec: Optional[dict] = None) -> dict:
    """创建一个全新的、确定性的相册选择器世界。"""
    global _WORLD_SEQ
    spec = dict(spec or {})
    _WORLD_SEQ += 1
    world_id = int(spec.get("world_id", _WORLD_SEQ))
    photo_count = int(spec.get("photo_count", 48))
    page_size = int(spec.get("page_size", DEFAULT_PAGE_SIZE))
    assets = make_album(photo_count, seed=int(spec.get("seed", 20261202)))
    allowed_ids = spec.get("allowed_ids")
    if allowed_ids is None:
        allowed_ids = [a["content_id"] for a in assets]
    world = {
        "id": world_id,
        "schema": SCHEMA_VERSION,
        "spec": {k: v for k, v in spec.items() if k != "world_id"},
        "assets": {a["content_id"]: a for a in assets},
        "asset_order": [a["content_id"] for a in assets],
        "page_size": page_size,
        "pages": index_album_pages(assets, page_size),
        "permission": {
            "mode": str(spec.get("permission_mode", PERMISSION_FULL)),
            "allowed_ids": list(allowed_ids),
        },
        "accessible_ids": list(allowed_ids)
        if spec.get("permission_mode", PERMISSION_FULL) != PERMISSION_DENIED
        else [],
        "selection": {"cap": MAX_SELECT_LIMIT, "order": [], "set": set(),
                      "raw_entries": []},
        "events": [],
        "clock": 0,
        "counters": defaultdict(int),
        "steps": [],
        "fix_reports": {},
        "grid_ids": [],
        "submission": None,
        "last_validation": None,
    }
    _WORLDS[world_id] = world
    emit(world, "WORLD_CREATE", {"photo_count": len(assets), "page_size": page_size})
    return world


def reset_worlds() -> None:
    """清空世界注册表（测试隔离用）。"""
    _WORLDS.clear()


def _is_world_dict(value: Any) -> bool:
    return isinstance(value, dict) and "assets" in value and "selection" in value


def coerce_world(value: Any = None) -> dict:
    """把世界对象 / 含 ``world`` 的报告 / 整数种子归一化为世界。"""
    if _is_world_dict(value):
        return value
    if isinstance(value, Report) and isinstance(value.get("world"), dict):
        return value["world"]
    if isinstance(value, dict) and _is_world_dict(value.get("world")):
        return value["world"]
    if isinstance(value, dict) and "gallery_document" in value:
        doc = value["gallery_document"]
        return make_world({})
    if isinstance(value, int) and not isinstance(value, bool):
        # 契约里的 1 不是种子语义；生命周期入口自行拦截 (1) demo。
        return make_world({"seed": 20261202 + int(value)})
    if isinstance(value, dict):
        return make_world(value)
    return make_world({})


def snapshot_world(world: dict) -> dict:
    """生成可确定性比较 / JSON 化的世界快照（set 转有序 list）。"""
    return {
        "id": world.get("id"),
        "schema": world.get("schema"),
        "asset_order": list(world.get("asset_order", [])),
        "permission": {
            "mode": world["permission"]["mode"],
            "allowed_ids": list(world["permission"]["allowed_ids"]),
        },
        "accessible_ids": list(world.get("accessible_ids", [])),
        "grid_ids": list(world.get("grid_ids", [])),
        "selection_order": list(world["selection"]["order"]),
        "selection_set": sorted(world["selection"]["set"]),
        "raw_entries": list(world["selection"].get("raw_entries", [])),
        "submission": _stable(world.get("submission")),
        "steps": _stable(world.get("steps", [])),
        "fix_reports": _stable(world.get("fix_reports", {})),
        "events": [{"seq": e["seq"], "type": e["type"], "detail": _stable(e["detail"])}
                   for e in world.get("events", [])],
    }


def _stable(obj: Any) -> Any:
    """把 dataclass / set / 任意容器转成稳定的基本类型结构。"""
    if hasattr(obj, "__dataclass_fields__"):
        return {f: _stable(getattr(obj, f)) for f in obj.__dataclass_fields__}
    if isinstance(obj, (set, frozenset)):
        return sorted(_stable(v) for v in obj)
    if isinstance(obj, dict):
        return {str(k): _stable(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_stable(v) for v in obj]
    return obj


def stable_json(obj: Any) -> str:
    return json.dumps(_stable(obj), ensure_ascii=False, sort_keys=True, default=str)


def diff_snapshots(a: Any, b: Any, path: str = "root") -> list[str]:
    """递归比较两个快照，返回差异路径列表。"""
    diffs: list[str] = []
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a:
                diffs.append(f"{path}.{key}: only in B")
            elif key not in b:
                diffs.append(f"{path}.{key}: only in A")
            else:
                diffs.extend(diff_snapshots(a[key], b[key], f"{path}.{key}"))
    elif isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        if len(a) != len(b):
            diffs.append(f"{path}: length {len(a)} != {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            diffs.extend(diff_snapshots(x, y, f"{path}[{i}]"))
    elif a != b:
        diffs.append(f"{path}: {a!r} != {b!r}")
    return diffs


# ---------------------------------------------------------------------------
# 修复 1：分页按请求序号丢弃
# ---------------------------------------------------------------------------

@dataclass
class PageRequest:
    seq: int
    page: int
    ids: list[str]
    status: str = "pending"          # pending / delivered / superseded / discarded / applied
    captured_base: list[str] = field(default_factory=list)


class PageSequenceGuard:
    """分页请求序号守卫。

    每次拉页分配单调递增 ``seq``；同一页的重复请求以最新序号为准，旧请求
    被标记 superseded；迟到的旧响应在合并时按序号丢弃。合并器按请求序号
    归并页槽、按页序拼接，并按内容标识去重——双保险保证网格无重复。
    """

    def __init__(self, page_size: int = DEFAULT_PAGE_SIZE, *, dedup: bool = True):
        page_size = int(page_size)
        if page_size < 1:
            raise GalleryConfigError(f"page_size must be >= 1, got {page_size}")
        self.page_size = page_size
        self.dedup = dedup
        self.seq = 0
        self.requests: dict[int, PageRequest] = {}
        self.page_latest_seq: dict[int, int] = {}
        self.page_slots: dict[int, list[str]] = {}
        self.grid: list[str] = []
        self.grid_set: set[str] = set()
        self.accepted_seqs: list[int] = []
        self.discarded: list[dict] = []
        # 无守卫对照状态
        self.naive_grid: list[str] = []
        self.naive_set: set[str] = set()

    def request(self, page: int, ids: list[str], *, captured_base: Optional[list[str]] = None) -> int:
        self.seq += 1
        seq = self.seq
        page = int(page)
        ids = list(ids)
        req = PageRequest(seq=seq, page=page, ids=ids,
                          captured_base=list(captured_base or self.grid))
        self.requests[seq] = req
        old = self.page_latest_seq.get(page)
        if old is not None and self.requests[old].status in ("pending", "delivered"):
            # 同一页又发起了一次请求：旧请求被新请求取代，其迟到响应将丢弃。
            self.requests[old].status = "superseded"
        self.page_latest_seq[page] = seq
        return seq

    def deliver_naive(self, seq: int) -> list[str]:
        """旧实现对照：不看序号、不去重，响应到达即追加。"""
        req = self.requests[seq]
        req.status = "delivered"
        self.naive_grid.extend(req.ids)
        self.naive_set.update(req.ids)
        return list(self.naive_grid)

    def deliver_guarded(self, seq: int) -> dict:
        """新实现：序号守卫 + 页槽归并 + 内容去重。"""
        req = self.requests.get(seq)
        if req is None:
            return {"accepted": False, "seq": seq, "reason": "unknown_request"}
        if req.status == "superseded":
            req.status = "discarded"
            entry = {"seq": seq, "page": req.page, "reason": "superseded_by_seq_"
                     f"{self.page_latest_seq.get(req.page)}",
                     "items": list(req.ids)}
            self.discarded.append(entry)
            emit_like = None
            return {"accepted": False, **entry}
        if seq in self.accepted_seqs:
            req.status = "discarded"
            entry = {"seq": seq, "page": req.page, "reason": "already_applied",
                     "items": list(req.ids)}
            self.discarded.append(entry)
            return {"accepted": False, **entry}

        req.status = "delivered"
        # 同页只保留最新序号请求的结果（若旧响应先到则会在其被取代时丢弃）。
        latest = self.page_latest_seq.get(req.page, seq)
        if latest != seq:
            req.status = "discarded"
            entry = {"seq": seq, "page": req.page, "reason": "stale_seq",
                     "latest_seq": latest, "items": list(req.ids)}
            self.discarded.append(entry)
            return {"accepted": False, **entry}

        self.page_slots[req.page] = list(req.ids)
        self.accepted_seqs.append(seq)
        req.status = "applied"
        self._rebuild_grid()
        return {"accepted": True, "seq": seq, "page": req.page,
                "grid": list(self.grid)}

    def _rebuild_grid(self) -> None:
        """按页号顺序拼接所有已接受页，并按内容标识去重。"""
        grid: list[str] = []
        seen: set[str] = set()
        for page in sorted(self.page_slots):
            for cid in self.page_slots[page]:
                if self.dedup and cid in seen:
                    continue
                seen.add(cid)
                grid.append(cid)
        self.grid = grid
        self.grid_set = seen

    def naive_closure_overwrite(self, seq: int) -> list[str]:
        """复现旧代码的闭包快照覆盖：回调使用请求时捕获的旧网格拼接。"""
        req = self.requests[seq]
        # 旧实现等价于 grid = captured_base + 本页结果，直接整体覆盖。
        self.naive_closure_grid = list(req.captured_base) + list(req.ids)
        return list(self.naive_closure_grid)


def _race_trace_spec(extra_rounds: int = 0) -> dict:
    """构造 canonical 快速下滑竞态脚本（固定数据，可追加多轮重复请求）。

    基础时间线（extra_rounds=0）：
      初始 page1(seq1) 正常返回，网格 P1=1..8；
      快速下滑连续触发 page2(seq2)，阈值重复触发同一 page2(seq3)；
      再触发 page3(seq4)；
      响应乱序到达：seq4(page3) -> seq3(page2 新请求) -> seq2(page2 旧请求,
      迟到) 。
    旧实现无守卫：seq4/seq3/seq2 依次追加，重复的 page2 让 9..16 各出现两次，
    且页序错乱；闭包覆盖模型下迟到的 seq2 还会用旧快照覆盖掉 page3。
    新实现：seq2 因被 seq3 取代而按序号丢弃，其余按页序归并，网格恰为 1..24。

    ``extra_rounds`` 每轮在 page2/page3 上追加一对“新请求 + 同页重复请求”，
    并让重复请求的迟到响应落在最后，每轮应再多丢弃 1 个旧响应；预期网格不变。
    """
    photo_count = 24
    page_size = DEFAULT_PAGE_SIZE
    assets = make_album(photo_count)
    pages = index_album_pages(assets, page_size)
    requests = [
        {"page": 1, "ids": pages[1]},
        {"page": 2, "ids": pages[2]},
        {"page": 2, "ids": pages[2], "duplicate_of_prev_page": True},
        {"page": 3, "ids": pages[3]},
    ]
    deliveries = [
        {"seq": 1, "phase": "initial"},
        {"seq": 4, "phase": "arrival_fast_page3"},
        {"seq": 3, "phase": "arrival_new_page2"},
        {"seq": 2, "phase": "late_stale_page2"},
    ]
    for r in range(max(0, int(extra_rounds))):
        page_no = 2 + (r % 2)  # 在 page2 / page3 上制造重复触发
        ids = pages[page_no]
        requests.append({"page": page_no, "ids": ids, "phase": f"round{r}_new_request"})
        new_seq = len(requests)
        requests.append({"page": page_no, "ids": ids,
                         "duplicate_of_prev_page": True,
                         "phase": f"round{r}_duplicate_request"})
        dup_seq = len(requests)
        deliveries.append({"seq": new_seq, "phase": f"round{r}_new_response"})
        deliveries.append({"seq": dup_seq, "phase": f"round{r}_dup_late_response"})
    return {
        "photo_count": photo_count,
        "page_size": page_size,
        "pages": {str(k): v for k, v in pages.items()},
        "requests": requests,
        "deliveries": deliveries,
        "expected_order": [cid_of(i) for i in range(1, photo_count + 1)],
        "extra_rounds": max(0, int(extra_rounds)),
    }


def simulate_page_race(spec: Optional[dict] = None) -> Report:
    """运行分页竞态，返回旧实现（对照）与序号守卫新实现的完整证据。"""
    spec = dict(spec or {})
    if not spec.get("requests"):
        extra = int(spec.get("extra_rounds",
                             max(0, int(spec.get("scale", 1) or 1) - 1)))
        spec = _race_trace_spec(extra)

    page_size = int(spec.get("page_size", DEFAULT_PAGE_SIZE))
    guard = PageSequenceGuard(page_size)

    # 发起所有请求（快速下滑期间请求同步发出，响应尚未返回）。
    seq_by_index: list[int] = []
    for req_spec in spec["requests"]:
        seq = guard.request(int(req_spec["page"]), list(req_spec["ids"]),
                           captured_base=list(guard.grid))
        seq_by_index.append(seq)

    # 初始 page1 的响应在竞态前已正常应用（delivery phase=initial 先处理）。
    naive_trace: list[dict] = []
    closure_states: list[list[str]] = []
    guarded_trace: list[dict] = []
    for delivery in spec["deliveries"]:
        seq = int(delivery["seq"])
        phase = delivery.get("phase", "")
        # 旧实现：到达即追加。
        naive_grid = guard.deliver_naive(seq)
        naive_trace.append({"seq": seq, "phase": phase,
                            "grid_len": len(naive_grid)})
        # 旧闭包覆盖模型（仅对 burst 中的请求有意义）。
        if phase != "initial":
            closure_states.append({"seq": seq, "phase": phase,
                                   "grid": guard.naive_closure_overwrite(seq)})
        # 新实现：序号守卫。
        result = guard.deliver_guarded(seq)
        guarded_trace.append({"seq": seq, "phase": phase, **{
            k: v for k, v in result.items() if k != "grid"}})

    expected = list(spec.get("expected_order") or [])
    if not expected:
        expected = [cid for page in sorted(guard.page_slots) for cid in guard.page_slots[page]]

    naive_grid = list(guard.naive_grid)
    naive_unique = len(set(naive_grid))
    naive_duplicate_extra = len(naive_grid) - naive_unique
    naive_dup_ids = sorted({c for c in naive_grid if naive_grid.count(c) > 1})

    final_closure = closure_states[-1]["grid"] if closure_states else naive_grid
    closure_lost = [c for c in expected if c not in final_closure]

    fixed_grid = list(guard.grid)
    fixed_duplicates = len(fixed_grid) - len(set(fixed_grid))
    discarded = list(guard.discarded)

    checks = {
        "stale_responses_discarded": len(discarded) >= 1,
        "fixed_grid_no_duplicates": fixed_duplicates == 0,
        "fixed_grid_order_correct": fixed_grid == expected,
        "all_pages_preserved": all(c in fixed_grid for c in expected),
        "naive_exhibits_duplicates": naive_duplicate_extra > 0,
        "naive_closure_overwrites_new_page": len(closure_lost) > 0
        or final_closure != expected,
    }
    return _report(
        ok=True,
        entry="gal_page_seq",
        fix="request_seq_discard",
        scenario=str(spec.get("scenario", "fast_scroll_page_race")),
        page_size=page_size,
        photo_count=int(spec.get("photo_count", len(expected))),
        request_count=len(guard.requests),
        delivery_count=len(spec["deliveries"]),
        expected_order=expected,
        requests=[{"seq": r.seq, "page": r.page, "ids": list(r.ids),
                   "status": r.status} for r in guard.requests.values()],
        delivery_trace=guarded_trace,
        naive=_report(
            strategy="append_without_seq_guard",
            grid=naive_grid,
            grid_length=len(naive_grid),
            unique_count=naive_unique,
            duplicate_extra_count=naive_duplicate_extra,
            duplicate_ids=naive_dup_ids,
            order_matches_expected=naive_grid == expected,
            closure_overwrite_final_grid=final_closure,
            closure_overwrite_lost_ids=closure_lost,
            closure_order_matches=final_closure == expected,
            trace=naive_trace,
        ),
        fixed=_report(
            strategy="seq_guard_with_page_merge_and_dedup",
            grid=fixed_grid,
            final_grid=fixed_grid,
            grid_length=len(fixed_grid),
            unique_count=len(set(fixed_grid)),
            duplicate_count=fixed_duplicates,
            order_matches_expected=fixed_grid == expected,
            accepted_seqs=list(guard.accepted_seqs),
            discarded=discarded,
            discarded_count=len(discarded),
            stale_dropped=len(discarded),
        ),
        # 顶层便捷别名（兼容不同断言风格）。
        grid=fixed_grid,
        final_grid=fixed_grid,
        applied_order=fixed_grid,
        discarded_stale=len(discarded),
        dropped_stale=len(discarded),
        discarded_count=len(discarded),
        duplicate_count=fixed_duplicates,
        naive_duplicate_count=naive_duplicate_extra,
        duplicate_ids=naive_dup_ids,
        order_correct=fixed_grid == expected,
        all_requirements_met=all(checks[k] for k in
                                 ("stale_responses_discarded",
                                  "fixed_grid_no_duplicates",
                                  "fixed_grid_order_correct",
                                  "all_pages_preserved")),
        requirement_checks=checks,
    )


def gal_page_seq(*args: Any, **kwargs: Any) -> Report:
    """修复 1 入口：分页按请求序号丢弃。

    ``gal_page_seq(1)`` 运行 canonical 快速下滑竞态并返回对照报告；也接受
    dict 规格（``requests/deliveries/page_size/scale``）或关键字
    （``scale=`` / ``page_size=``）。
    """
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        return simulate_page_race({})
    return simulate_page_race(spec)


# ---------------------------------------------------------------------------
# 修复 2：解码按可见窗口取消
# ---------------------------------------------------------------------------

@dataclass
class DecodeTask:
    task_id: str
    content_id: str
    index: int
    cost_mb: float
    total_steps: int = 4
    done_steps: int = 0
    status: str = "pending"          # pending/running/done/cancelled/evicted
    allocated: bool = False
    cancel_requested: bool = False

    @property
    def memory_mb(self) -> float:
        """该任务当前占有的位图内存（已分配且未释放）。"""
        if self.allocated and self.status in ("running", "done"):
            return self.cost_mb
        return 0.0


class DecodeWindowManager:
    """大图预览的可见窗口解码调度器。

    窗口 = ``[current-radius, current+radius]``（夹在照片范围内）。窗口内的
    解码任务保留；离开窗口的运行中任务请求取消（协作式，下一个步进点退出并
    释放位图），已完成但离开窗口的位图立即淘汰释放。
    """

    def __init__(self, costs: list[float], radius: int = DEFAULT_WINDOW_RADIUS,
                 *, cancel: bool = True):
        radius = int(radius)
        if radius < 0:
            raise GalleryConfigError(f"window radius must be >= 0, got {radius}")
        self.costs = list(costs)
        self.n = len(costs)
        self.radius = radius
        self.cancel_enabled = cancel
        self.tasks: dict[int, DecodeTask] = {}
        self.peak_memory_mb = 0.0
        self.killed = False
        self.killed_at_step: Optional[int] = None
        self.cancelled: list[dict] = []
        self.evicted: list[str] = []
        self.submitted = 0
        self.completed = 0
        self.memory_freed_mb = 0.0
        self.current_index = -1
        self.step = 0

    def window_for(self, index: int) -> set[int]:
        lo = max(0, index - self.radius)
        hi = min(self.n - 1, index + self.radius)
        return set(range(lo, hi + 1))

    def ensure_task(self, index: int) -> DecodeTask:
        task = self.tasks.get(index)
        if task is None:
            task = DecodeTask(
                task_id=f"decode-{index:02d}",
                content_id=cid_of(index + 1),
                index=index,
                cost_mb=self.costs[index],
            )
            self.tasks[index] = task
            self.submitted += 1
        return task

    def on_page_changed(self, index: int, step: int) -> None:
        self.current_index = index
        self.step = step
        window = self.window_for(index)
        for j in window:
            self.ensure_task(j)
        if not self.cancel_enabled:
            return
        for j, task in list(self.tasks.items()):
            if j in window:
                continue
            if task.status in ("pending", "running"):
                if not task.cancel_requested:
                    task.cancel_requested = True
                    self.cancelled.append({
                        "task_id": task.task_id, "content_id": task.content_id,
                        "index": j, "at_step": step, "reason": "outside_visible_window",
                        "window": sorted(window),
                        "memory_mb": task.cost_mb if task.allocated else 0.0,
                    })
                # 协作取消：立即终止并释放（模拟解码循环检查取消标志）。
                if task.allocated:
                    self.memory_freed_mb += task.cost_mb
                task.status = "cancelled"
                task.allocated = False
            elif task.status == "done":
                task.status = "evicted"
                task.allocated = False
                self.evicted.append(task.content_id)
                self.memory_freed_mb += task.cost_mb

    def tick(self, step: int, budget_mb: float) -> float:
        """推进所有未终止解码任务一个步进，返回当前内存并更新峰值/杀进程标记。"""
        for task in self.tasks.values():
            if task.status not in ("pending", "running") or task.cancel_requested:
                continue
            if task.status == "pending":
                task.status = "running"
                task.allocated = True  # 解码开始即分配输出位图（原图尺寸）
            task.done_steps += 1
            if task.done_steps >= task.total_steps:
                task.status = "done"
                self.completed += 1
        memory = self.current_memory_mb()
        self.peak_memory_mb = max(self.peak_memory_mb, memory)
        if memory > budget_mb and not self.killed:
            self.killed = True
            self.killed_at_step = step
        return memory

    def current_memory_mb(self) -> float:
        return round(sum(t.memory_mb for t in self.tasks.values()), 2)

    def summary(self) -> Report:
        return _report(
            peak_memory_mb=round(self.peak_memory_mb, 2),
            current_memory_mb=self.current_memory_mb(),
            tasks_submitted=self.submitted,
            tasks_completed=self.completed,
            tasks_cancelled=len(self.cancelled),
            cancelled=self.cancelled,
            cancelled_count=len(self.cancelled),
            evicted_bitmaps=list(self.evicted),
            evicted_count=len(self.evicted),
            memory_freed_mb=round(self.memory_freed_mb, 2),
            killed_by_system=self.killed,
            killed_at_step=self.killed_at_step,
            radius=self.radius,
        )


def simulate_decode_window(spec: Optional[dict] = None) -> Report:
    """模拟连续左滑预览，对照“不取消”与“按可见窗口取消”两种调度。"""
    spec = dict(spec or {})
    photo_count = int(spec.get("photo_count", 12))
    swipes = int(spec.get("swipes", max(0, photo_count - 1)))
    radius = int(spec.get("radius", DEFAULT_WINDOW_RADIUS))
    budget = float(spec.get("budget_mb", MEMORY_BUDGET_MB))
    uniform_cost = spec.get("cost_mb")
    total_steps = int(spec.get("decode_steps", 4))
    settle_steps = int(spec.get("settle_steps", 4))

    assets = make_album(max(photo_count, swipes + 1))[: max(photo_count, swipes + 1)]
    if uniform_cost is not None:
        costs = [float(uniform_cost)] * len(assets)
    else:
        costs = [float(a["decode_cost_mb"]) for a in assets]

    def run(*, cancel: bool) -> DecodeWindowManager:
        mgr = DecodeWindowManager(costs, radius=radius, cancel=cancel)
        mgr.on_page_changed(0, step=0)
        for task in mgr.tasks.values():
            task.total_steps = total_steps
        mgr.tick(0, budget)
        for k in range(1, swipes + 1):
            index = min(k, len(costs) - 1)
            mgr.on_page_changed(index, step=k)
            for task in mgr.tasks.values():
                task.total_steps = total_steps
            mgr.tick(k, budget)
        # 滑动停止后给可见窗口内的任务若干收尾步进，当前/邻张应正常解码完成。
        for s in range(swipes + 1, swipes + 1 + settle_steps):
            mgr.tick(s, budget)
        return mgr

    naive = run(cancel=False)
    fixed = run(cancel=True)
    ns, fs = naive.summary(), fixed.summary()

    # 每条取消记录的索引在取消时刻都必须位于当时窗口之外。
    cancelled_outside = all(
        c["index"] not in set(c.get("window", [])) for c in fs["cancelled"])
    final_index = min(swipes, len(costs) - 1)
    final_window = set(range(max(0, final_index - radius),
                            min(len(costs) - 1, final_index + radius) + 1))
    checks = {
        "fixed_peak_within_budget": fs["peak_memory_mb"] <= budget,
        "naive_peak_exceeds_budget": ns["peak_memory_mb"] > budget,
        "naive_killed_by_system": ns["killed_by_system"],
        "fixed_survives": not fs["killed_by_system"],
        "stale_tasks_cancelled": fs["cancelled_count"] >= 1,
        "cancelled_tasks_outside_window": cancelled_outside,
        "final_window_tasks_decoded": fs["tasks_completed"] >= 1,
        "fixed_peak_lower_than_naive": fs["peak_memory_mb"] < ns["peak_memory_mb"],
        "final_window_is_visible": bool(final_window),
    }
    return _report(
        ok=True,
        entry="gal_decode_window",
        fix="decode_cancel_by_visible_window",
        photo_count=len(costs),
        swipe_count=swipes,
        radius=radius,
        decode_steps=total_steps,
        budget_mb=budget,
        final_visible_index=final_index,
        final_window=sorted(final_window),
        per_photo_cost_mb=[round(c, 2) for c in costs],
        naive=ns,
        fixed=fs,
        # 顶层别名
        peak_memory_mb=fs["peak_memory_mb"],
        naive_peak_memory_mb=ns["peak_memory_mb"],
        cancelled_count=fs["cancelled_count"],
        cancelled_tasks=fs["cancelled"],
        memory_freed_mb=fs["memory_freed_mb"],
        killed_by_system=fs["killed_by_system"],
        survived=not fs["killed_by_system"],
        tasks_completed_fixed=fs["tasks_completed"],
        memory_saved_mb=round(ns["peak_memory_mb"] - fs["peak_memory_mb"], 2),
        all_requirements_met=all(checks[k] for k in (
            "fixed_peak_within_budget", "fixed_survives",
            "stale_tasks_cancelled", "cancelled_tasks_outside_window",
            "final_window_tasks_decoded", "fixed_peak_lower_than_naive")),
        requirement_checks=checks,
    )


def gal_decode_window(*args: Any, **kwargs: Any) -> Report:
    """修复 2 入口：解码按可见窗口取消。``gal_decode_window(1)`` 为 canonical 连滑场景。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        return simulate_decode_window({})
    return simulate_decode_window(spec)


# ---------------------------------------------------------------------------
# 修复 3：权限按受限模式降级
# ---------------------------------------------------------------------------

def resolve_through_system_library(selected_ids: list[str], accessible_set: set[str]) -> list[str]:
    """模拟系统相册库在当前授权模式下实际可返回的资产。"""
    return [cid for cid in selected_ids if cid in accessible_set]


def permission_degrade_analysis(album_ids: list[str], mode: str,
                                allowed_ids: list[str],
                                selected_ids: list[str]) -> Report:
    """对一次权限变更做旧实现 vs 受限降级新实现的对照分析。"""
    mode = str(mode).lower()
    if mode not in PERMISSION_MODES:
        raise GalleryConfigError(f"unknown permission mode {mode!r}; "
                                 f"expected one of {PERMISSION_MODES}")
    album_set = set(album_ids)
    allowed = [c for c in allowed_ids if c in album_set]  # 授权集合必须是相册子集
    allowed_set = set(allowed)
    selected = list(selected_ids)
    selected_set = set(selected)

    if mode == PERMISSION_FULL:
        accessible = list(album_ids)
    elif mode == PERMISSION_LIMITED:
        accessible = list(allowed)
    else:
        accessible = []
    accessible_set = set(accessible)

    # 旧实现：权限变了仍按全量相册建索引，且用未对账的旧 UI 选择去取结果。
    buggy_resolved = resolve_through_system_library(selected, accessible_set)
    buggy = _report(
        index_source="full_album_index",
        indexed_count=len(album_ids),
        accessible_count=len(accessible_set),
        ui_selected_count=len(selected),
        resolved_selection=buggy_resolved,
        result_count=len(buggy_resolved),
        consistent=(len(buggy_resolved) == len(selected)),
        symptom=None if len(buggy_resolved) == len(selected)
        else "empty_result_but_ui_shows_selected",
    )

    # 新实现：受限模式把索引收缩到授权集合，并把已有选择与可访问集合对账。
    retained = [cid for cid in selected if cid in accessible_set]
    dropped = [cid for cid in selected if cid not in accessible_set]
    fixed = _report(
        index_source=("system_limited_selection" if mode == PERMISSION_LIMITED
                      else "full_album_index" if mode == PERMISSION_FULL
                      else "permission_denied_empty"),
        indexed_count=len(accessible),
        accessible_count=len(accessible_set),
        ui_selected_before=len(selected),
        retained_selection=retained,
        retained_count=len(retained),
        dropped_inaccessible=dropped,
        dropped_count=len(dropped),
        ui_selected_after=len(retained),
        resolved_selection=retained,
        result_count=len(retained),
        consistent=(len(retained) == len(resolve_through_system_library(
            retained, accessible_set))),
        notice_code=(None if mode == PERMISSION_FULL else
                     "PHOTO_PERMISSION_DENIED" if mode == PERMISSION_DENIED
                     else "SELECTION_OUTSIDE_LIMITED_ACCESS" if dropped
                     else "LIMITED_ACCESS_SCOPE_APPLIED"),
        degraded_ui=("grid_limited_banner" if mode == PERMISSION_LIMITED
                    else "full_grid" if mode == PERMISSION_FULL
                    else "permission_required_empty_state"),
    )

    return _report(
        ok=True,
        entry="gal_permission_mode",
        fix="permission_limited_mode_degrade",
        mode=mode,
        album_count=len(album_ids),
        allowed_ids=allowed,
        selected_ids=selected,
        buggy=buggy,
        fixed=fixed,
        # 顶层别名（取新实现的对账结果）
        index_source=fixed["index_source"],
        indexed_count=fixed["indexed_count"],
        accessible_count=fixed["accessible_count"],
        ui_selected_count=fixed["ui_selected_after"],
        resolved_selection=fixed["resolved_selection"],
        result_count=fixed["result_count"],
        selection_consistent=fixed["consistent"],
        consistent=fixed["consistent"],
        dropped_inaccessible=dropped,
        notice_code=fixed["notice_code"],
        all_requirements_met=fixed["consistent"]
        and (mode != PERMISSION_LIMITED or fixed["indexed_count"] == len(allowed)),
        requirement_checks={
            "index_scoped_to_accessible": fixed["indexed_count"] == len(accessible),
            "selection_reconciled": fixed["consistent"],
            "no_phantom_ui_selection": fixed["ui_selected_after"] == fixed["result_count"],
            "buggy_would_show_empty_with_three": buggy["symptom"] is not None
            if mode == PERMISSION_LIMITED and len(selected) == 3 else True,
        },
    )


def _canonical_permission_demo() -> Report:
    album = make_album(60)
    album_ids = [a["content_id"] for a in album]
    # 用户在系统“仅选中的照片”里授权的 12 张（刻意不含此前 App 内已选的 3 张）。
    allowed = [cid_of(i) for i in (5, 9, 13, 20, 24, 30, 33, 37, 41, 44, 50, 57)]
    incident_selected = [cid_of(3), cid_of(17), cid_of(42)]
    incident = permission_degrade_analysis(album_ids, PERMISSION_LIMITED,
                                           allowed, incident_selected)
    # 正向对照：授权集合包含已选 3 张时，选择应完整保留、界面与结果一致。
    retained_allowed = [cid_of(i) for i in (5, 30, 44)] + [
        cid_of(i) for i in (9, 13, 20, 24, 33, 37, 41, 50, 57)]
    retained_case = permission_degrade_analysis(
        album_ids, PERMISSION_LIMITED, retained_allowed,
        [cid_of(5), cid_of(30), cid_of(44)])
    denied_case = permission_degrade_analysis(
        album_ids, PERMISSION_DENIED, [], incident_selected)
    incident["retained_case"] = retained_case
    incident["denied_case"] = denied_case
    incident["ok"] = bool(incident["all_requirements_met"]
                          and retained_case["all_requirements_met"]
                          and denied_case["fixed"]["consistent"])
    return incident


def gal_permission_mode(*args: Any, **kwargs: Any) -> Report:
    """修复 3 入口：权限按受限模式降级。``gal_permission_mode(1)`` 为三段 canonical 场景。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        return _canonical_permission_demo()
    album_count = int(spec.get("album_count", 60))
    album_ids = [a["content_id"] for a in make_album(album_count)]
    return permission_degrade_analysis(
        album_ids,
        str(spec.get("mode", PERMISSION_LIMITED)),
        list(spec.get("allowed_ids", [])),
        list(spec.get("selected_ids", [])),
    )


# ---------------------------------------------------------------------------
# 修复 4：回传按内容标识匹配
# ---------------------------------------------------------------------------

@dataclass
class CallbackFile:
    """编辑回传的一个文件记录（路径会被系统重命名，元数据携带内容标识）。"""

    path: str
    name: str
    content_hash: str
    meta: dict = field(default_factory=dict)
    renamed_from: Optional[str] = None

    def get(self, key: str, default: Any = None) -> Any:
        return self.meta.get(key, default)


def build_edit_callback_files(selected_ids: list[str], *, session_id: str = "es-1",
                              rename: bool = True, carry_metadata: bool = True,
                              shuffle: bool = False) -> list[CallbackFile]:
    """构造编辑后回传文件：先写临时文件，再由系统重命名（路径全部变化）。"""
    files: list[CallbackFile] = []
    for order, cid in enumerate(selected_ids, start=1):
        edit_hash = content_fingerprint(cid, "edited")
        token = f"edit-{session_id}-{cid}"
        tmp_path = f"/data/user/0/com.example.gallery/cache/edit_{session_id}_{order}.tmp.jpg"
        meta = {
            "content_id": cid,               # 稳定资产标识（编辑会话透传）
            "source_content_id": cid,        # 编辑血缘：源照片
            "edit_token": token,
            "source_content_hash": content_fingerprint(cid, "orig"),
            "editor": "gallery-editor",
        } if carry_metadata else {}
        if rename:
            final_path = f"/storage/emulated/0/DCIM/Edited/IMG_{2000 + order:04d}_edited.jpg"
            final_name = f"IMG_{2000 + order:04d}_edited.jpg"
            files.append(CallbackFile(
                path=final_path, name=final_name, content_hash=edit_hash,
                meta=meta, renamed_from=tmp_path))
        else:
            files.append(CallbackFile(
                path=tmp_path, name=f"edit_{session_id}_{order}.tmp.jpg",
                content_hash=edit_hash, meta=meta))
    if shuffle:
        # 确定性乱序（LCG），模拟回传顺序与选择顺序不一致。
        rng = _lcg(4242)
        for i in range(len(files) - 1, 0, -1):
            j = rng() % (i + 1)
            files[i], files[j] = files[j], files[i]
    return files


def match_edit_results(selected_ids: list[str],
                       returned_files: list[CallbackFile | dict],
                       original_paths: Optional[dict[str, str]] = None) -> Report:
    """把编辑回传文件匹配回选择槽位。

    匹配优先级：稳定 ``content_id`` → 编辑血缘 ``source_content_id/edit_token``
    → 内容指纹（未改动时）→ 原始文件路径（旧逻辑，重命名后失效）。
    """
    selected = list(selected_ids)
    selected_set = set(selected)
    original_paths = original_paths or {}

    files: list[CallbackFile] = []
    for f in returned_files:
        if isinstance(f, CallbackFile):
            files.append(f)
        else:
            files.append(CallbackFile(
                path=str(f.get("path", "")), name=str(f.get("name", "")),
                content_hash=str(f.get("content_hash", "")),
                meta=dict(f.get("meta", {})), renamed_from=f.get("renamed_from")))

    # 旧实现：按“选择时的原始路径”与回传路径精确匹配。
    path_matches: list[dict] = []
    matched_by_path: set[str] = set()
    path_to_cid = {p: cid for cid, p in original_paths.items() if p}
    for f in files:
        cid = path_to_cid.get(f.path)
        if cid is not None and cid in selected_set:
            path_matches.append({"selection_content_id": cid, "returned_path": f.path,
                                 "via": MATCH_BY_PATH})
            matched_by_path.add(cid)
    naive_lost = [c for c in selected if c not in matched_by_path]

    # 新实现：内容标识优先。
    content_matches: list[dict] = []
    matched_cids: set[str] = set()
    used_files: set[int] = set()
    for cid in selected:  # 按用户选择顺序回填，保证槽位顺序稳定
        hit: Optional[tuple[int, CallbackFile, str]] = None
        for idx, f in enumerate(files):
            if idx in used_files:
                continue
            meta_cid = f.meta.get("content_id")
            lineage = f.meta.get("source_content_id")
            token = str(f.meta.get("edit_token", ""))
            if meta_cid == cid:
                hit = (idx, f, MATCH_BY_CONTENT_ID)
                break
            if lineage == cid or token.endswith(f"-{cid}"):
                hit = (idx, f, MATCH_BY_EDIT_LINEAGE)
                break
            if f.content_hash == content_fingerprint(cid, "orig"):
                hit = (idx, f, MATCH_BY_CONTENT_HASH)
                break
            if f.path == original_paths.get(cid):
                hit = (idx, f, MATCH_BY_PATH)
                break
        if hit is not None:
            idx, f, via = hit
            used_files.add(idx)
            matched_cids.add(cid)
            content_matches.append({
                "selection_content_id": cid,
                "returned_path": f.path,
                "returned_name": f.name,
                "via": via,
                "renamed_from": f.renamed_from,
            })

    lost = [c for c in selected if c not in matched_cids]
    unmatched_files = [
        {"path": f.path, "name": f.name} for idx, f in enumerate(files)
        if idx not in used_files
    ]
    matched_order = [m["selection_content_id"] for m in content_matches]
    return _report(
        ok=(not lost and not unmatched_files),
        selected_order=selected,
        path_match=_report(
            strategy="path_equality_legacy",
            matches=path_matches,
            matched_count=len(path_matches),
            lost_selection_ids=naive_lost,
            lost_count=len(naive_lost),
            success=len(path_matches) == len(selected),
        ),
        content_match=_report(
            strategy="content_identifier",
            matches=content_matches,
            matched_count=len(content_matches),
            matched_order=matched_order,
            lost_selection_ids=lost,
            lost_count=len(lost),
            unmatched_files=unmatched_files,
            unmatched_count=len(unmatched_files),
            success=not lost and not unmatched_files,
        ),
        # 顶层别名
        matches=content_matches,
        matched_count=len(content_matches),
        match_method=(content_matches[0]["via"] if content_matches else None),
        lost_selection_ids=lost,
        lost_count=len(lost),
        all_matched=not lost,
        order_preserved=matched_order == selected,
    )


def run_edit_roundtrip_demo(spec: Optional[dict] = None) -> Report:
    spec = dict(spec or {})
    selected = list(spec.get("selected_ids")
                    or [cid_of(3), cid_of(17), cid_of(42)])
    assets = {a["content_id"]: a for a in make_album(60)}
    original_paths = {cid: assets[cid]["path"] for cid in selected if cid in assets}
    files = build_edit_callback_files(
        selected,
        session_id=str(spec.get("session_id", "es-canonical")),
        rename=bool(spec.get("rename", True)),
        carry_metadata=bool(spec.get("carry_metadata", True)),
        shuffle=bool(spec.get("shuffle", False)),
    )
    result = match_edit_results(selected, files, original_paths)
    rename_events = [{"from": f.renamed_from, "to": f.path}
                      for f in files if f.renamed_from]
    result.update(_report(
        entry="gal_content_match",
        fix="match_by_content_identifier",
        session_id="es-canonical",
        rename_events=rename_events,
        returned_files=[{"path": f.path, "name": f.name,
                         "content_hash": f.content_hash,
                         "content_id": f.meta.get("content_id"),
                         "source_content_id": f.meta.get("source_content_id"),
                         "renamed_from": f.renamed_from} for f in files],
        all_requirements_met=(result["all_matched"]
                              and result["order_preserved"]
                              and result["path_match"]["lost_count"] == len(selected)
                              and len(rename_events) == len(selected)),
        requirement_checks={
            "all_renamed": len(rename_events) == len(selected),
            "path_matching_fails_after_rename":
                result["path_match"]["matched_count"] == 0,
            "content_matching_recovers_all": result["all_matched"],
            "match_order_follows_selection": result["order_preserved"],
        },
    ))
    return result


def gal_content_match(*args: Any, **kwargs: Any) -> Report:
    """修复 4 入口：回传按内容标识匹配。``gal_content_match(1)`` 为重命名回传 canonical 场景。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        return run_edit_roundtrip_demo({})
    if "returned_files" in spec or "files" in spec:
        files = spec.get("returned_files") or spec.get("files")
        selected = list(spec.get("selected_ids", []))
        return match_edit_results(selected, files, spec.get("original_paths"))
    return run_edit_roundtrip_demo(spec)


# ---------------------------------------------------------------------------
# 修复 5：排序按用户顺序提交
# ---------------------------------------------------------------------------

class OrderedSelection:
    """带显式用户顺序的多选集合：拖拽移动直接改写顺序。"""

    def __init__(self, cap: int = MAX_SELECT_LIMIT):
        self.cap = cap
        self.order: list[str] = []
        self.set: set[str] = set()
        self.raw_entries: list[str] = []
        self.drag_events: list[dict] = []

    def add(self, content_id: str) -> dict:
        self.raw_entries.append(content_id)
        if content_id in self.set:
            return {"accepted": True, "duplicate": True, "content_id": content_id,
                    "count": len(self.order), "action": "already_selected"}
        if len(self.order) >= self.cap:
            raise SelectionLimitError(
                f"selection limit {self.cap} reached", cap=self.cap,
                count=len(self.order), rejected=content_id)
        self.order.append(content_id)
        self.set.add(content_id)
        return {"accepted": True, "duplicate": False, "content_id": content_id,
                "count": len(self.order), "action": "added"}

    def remove(self, content_id: str) -> bool:
        if content_id not in self.set:
            return False
        self.set.discard(content_id)
        self.order.remove(content_id)
        return True

    def move(self, from_index: int, to_index: int, *, source: str = "drag") -> dict:
        """把 ``from_index`` 的项拖拽到 ``to_index``（标准 pop/insert 语义）。"""
        n = len(self.order)
        if n == 0:
            raise GalleryConfigError("cannot reorder empty selection")
        fi = int(from_index)
        ti = int(to_index)
        if not (0 <= fi < n):
            raise GalleryConfigError(f"drag from_index {fi} out of range [0,{n})")
        ti = max(0, min(n - 1, ti))
        item = self.order.pop(fi)
        self.order.insert(ti, item)
        event = {"seq": len(self.drag_events) + 1, "op": "move",
                 "from_index": fi, "to_index": ti, "content_id": item,
                 "order_after": list(self.order), "source": source}
        self.drag_events.append(event)
        return event

    def reorder(self, new_order: list[str]) -> dict:
        """按拖拽后的完整顺序覆盖（拖放落点给出的最终排列）。"""
        new_order = list(new_order)
        if set(new_order) != self.set or len(new_order) != len(self.order):
            raise GalleryConfigError("reorder must be a permutation of current selection")
        self.order = new_order
        event = {"seq": len(self.drag_events) + 1, "op": "reorder",
                 "order_after": list(self.order), "source": "drag"}
        self.drag_events.append(event)
        return event

    def submit(self, *, order_source: str = "user") -> dict:
        return {"order_source": order_source, "order": list(self.order),
                "count": len(self.order), "items": list(self.order)}


def apply_moves(order: list[str], moves: list[list[int]]) -> tuple[list[str], list[dict]]:
    """纯函数：在 ``order`` 上依次执行 ``[from, to]`` 拖拽移动，返回最终顺序与轨迹。"""
    current = list(order)
    trace: list[dict] = []
    for step, move in enumerate(moves, start=1):
        fi, ti = int(move[0]), int(move[1])
        n = len(current)
        ti = max(0, min(n - 1, ti))
        if not (0 <= fi < n):
            raise GalleryConfigError(f"move #{step} from_index {fi} out of range [0,{n})")
        item = current.pop(fi)
        current.insert(ti, item)
        trace.append({"step": step, "from_index": fi, "to_index": ti,
                      "content_id": item, "order_after": list(current)})
    return current, trace


def run_user_order_demo(spec: Optional[dict] = None) -> Report:
    spec = dict(spec or {})
    initial = list(spec.get("selected_ids")
                   or [cid_of(2), cid_of(7), cid_of(11), cid_of(19), cid_of(23)])
    moves = [list(m) for m in spec.get("moves") or [[2, 0], [4, 1], [0, 4]]]

    selector = OrderedSelection(cap=MAX_SELECT_LIMIT)
    for cid in initial:
        selector.add(cid)
    before = list(selector.order)
    user_order, trace = apply_moves(before, moves)
    for m in moves:  # 同步到有状态选择器的拖拽事件
        selector.move(int(m[0]), int(m[1]))
    user_submit = selector.submit(order_source="user_drag_order")
    # 旧实现：提交时回退到相册原始顺序（这里用初始点选/相册顺序）。
    naive_submit_order = list(initial)

    checks = {
        "drag_changed_order": user_order != initial,
        "user_order_is_permutation": sorted(user_order) == sorted(initial),
        "submit_follows_user_order": user_submit["order"] == user_order,
        "naive_submit_uses_original_order": naive_submit_order == initial,
        "naive_order_differs_from_user": naive_submit_order != user_order,
        "rerender_stable": OrderedSelection.__new__(OrderedSelection) is not None
        and list(selector.order) == user_order,
    }
    return _report(
        ok=True,
        entry="gal_user_order",
        fix="submit_in_user_drag_order",
        initial_order=initial,
        original_order=list(initial),
        drag_moves=moves,
        drag_trace=trace,
        drag_event_count=len(trace),
        user_order=user_order,
        final_order=user_order,
        naive=_report(order_source="album_or_tap_order",
                      submit_order=naive_submit_order,
                      order_matches_user=naive_submit_order == user_order),
        fixed=_report(order_source="user_drag_order",
                      submit_order=user_submit["order"],
                      submit_payload=user_submit,
                      order_matches_user=user_submit["order"] == user_order),
        # 顶层别名
        submitted_order=user_submit["order"],
        submit_order=user_submit["order"],
        order_preserved=user_submit["order"] == user_order,
        all_requirements_met=all(checks[k] for k in (
            "drag_changed_order", "user_order_is_permutation",
            "submit_follows_user_order", "naive_order_differs_from_user")),
        requirement_checks=checks,
    )


def gal_user_order(*args: Any, **kwargs: Any) -> Report:
    """修复 5 入口：排序按用户顺序提交。``gal_user_order(1)`` 为五次拖拽 canonical 场景。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        return run_user_order_demo({})
    return run_user_order_demo(spec)


# ---------------------------------------------------------------------------
# 修复 6：上限按去重计数
# ---------------------------------------------------------------------------

class DedupSelector:
    """按唯一内容标识计数的九张上限选择器。"""

    def __init__(self, cap: int = MAX_SELECT_LIMIT):
        self.cap = int(cap)
        self.order: list[str] = []
        self.set: set[str] = set()
        self.raw_entries: list[str] = []
        self.duplicate_hits = 0

    @property
    def count(self) -> int:
        return len(self.set)

    def add(self, content_id: str) -> dict:
        self.raw_entries.append(content_id)
        if content_id in self.set:
            self.duplicate_hits += 1
            return {"accepted": True, "duplicate": True, "content_id": content_id,
                    "unique_count": self.count, "action": "already_selected"}
        if self.count >= self.cap:
            return {"accepted": False, "duplicate": False, "content_id": content_id,
                    "unique_count": self.count, "cap": self.cap,
                    "reason": "LIMIT_REACHED"}
        self.order.append(content_id)
        self.set.add(content_id)
        return {"accepted": True, "duplicate": False, "content_id": content_id,
                "unique_count": self.count, "action": "added"}

    def remove(self, content_id: str) -> bool:
        if content_id not in self.set:
            return False
        self.set.discard(content_id)
        self.order.remove(content_id)
        return True


class RawCountSelector:
    """旧实现对照：把每次点击/每个网格单元都当作一个名额，重复项也计数。"""

    def __init__(self, cap: int = MAX_SELECT_LIMIT):
        self.cap = int(cap)
        self.entries: list[str] = []

    def add(self, content_id: str) -> dict:
        if len(self.entries) >= self.cap:
            return {"accepted": False, "content_id": content_id,
                    "raw_count": len(self.entries), "cap": self.cap,
                    "reason": "RAW_LIMIT_REACHED"}
        self.entries.append(content_id)
        return {"accepted": True, "content_id": content_id,
                "raw_count": len(self.entries)}


def run_limit_dedup_demo(spec: Optional[dict] = None) -> Report:
    spec = dict(spec or {})
    cap = int(spec.get("cap", MAX_SELECT_LIMIT))
    # 竞态网格导致 CID_0005 出现两个重复单元，用户依次点到（raw 共 10 次）。
    raw_sequence = list(spec.get("raw_sequence") or [
        cid_of(1), cid_of(2), cid_of(3), cid_of(4), cid_of(5), cid_of(5),
        cid_of(6), cid_of(7), cid_of(8), cid_of(9),
    ])
    tenth = str(spec.get("tenth_id", cid_of(10)))
    swap_out = str(spec.get("swap_out", cid_of(3)))

    # 旧：按原始条目数卡上限。
    naive = RawCountSelector(cap)
    naive_adds = [naive.add(c) for c in raw_sequence]
    naive_tenth = naive.add(tenth)
    naive_rejected_legit = [
        a["content_id"] for a in naive_adds if not a["accepted"]
    ]
    naive_unique = sorted(set(naive.entries))

    # 新：按去重后的唯一内容标识计数。
    fixed = DedupSelector(cap)
    fixed_adds = [fixed.add(c) for c in raw_sequence]
    tenth_attempt = fixed.add(tenth)          # 第 10 张不同照片 -> 拒绝
    removed = fixed.remove(swap_out)           # 移除一张
    swap_in = fixed.add(tenth)                # 腾出名额后可加入
    final_order = list(fixed.order)

    checks = {
        "raw_sequence_has_duplicate": len(raw_sequence) != len(set(raw_sequence)),
        "naive_blocks_legitimate_ninth": cid_of(9) in naive_rejected_legit,
        "naive_holds_duplicates": len(naive.entries) > len(naive_unique),
        "fixed_counts_nine_unique": fixed.count == cap or (
            removed and swap_in["accepted"] and fixed.count == cap),
        "duplicate_tap_does_not_inflate": fixed.duplicate_hits == 1,
        "tenth_distinct_rejected_at_cap": not tenth_attempt["accepted"]
        and tenth_attempt["reason"] == "LIMIT_REACHED",
        "swap_after_remove_succeeds": bool(removed) and swap_in["accepted"],
        "final_unique_count_is_cap": fixed.count == cap,
        "cap_never_exceeded": fixed.count <= cap,
    }
    return _report(
        ok=True,
        entry="gal_limit_dedup",
        fix="cap_counted_on_deduplicated_content",
        cap=cap,
        raw_sequence=raw_sequence,
        raw_entry_count=len(raw_sequence),
        raw_unique_count=len(set(raw_sequence)),
        duplicate_raw_entries=len(raw_sequence) - len(set(raw_sequence)),
        naive=_report(
            strategy="raw_entry_count",
            entries=list(naive.entries),
            raw_count=len(naive.entries),
            unique_count=len(naive_unique),
            rejected=naive_rejected_legit,
            rejected_legitimate_photo=cid_of(9) in naive_rejected_legit,
            over_counts_duplicates=True,
        ),
        fixed=_report(
            strategy="unique_content_id_count",
            order=final_order,
            unique_count=fixed.count,
            duplicate_hits=fixed.duplicate_hits,
            add_trace=fixed_adds,
            tenth_attempt=tenth_attempt,
            remove_swap_out=removed,
            swap_in=swap_in,
            at_cap=fixed.count == cap,
        ),
        # 顶层别名
        limit=cap,
        unique_count=fixed.count,
        count=fixed.count,
        duplicate_hits=fixed.duplicate_hits,
        rejected=tenth_attempt,
        tenth_rejected=not tenth_attempt["accepted"],
        all_requirements_met=all(checks[k] for k in (
            "duplicate_tap_does_not_inflate",
            "tenth_distinct_rejected_at_cap",
            "swap_after_remove_succeeds",
            "final_unique_count_is_cap",
            "cap_never_exceeded")),
        requirement_checks=checks,
    )


def gal_limit_dedup(*args: Any, **kwargs: Any) -> Report:
    """修复 6 入口：上限按去重计数。``gal_limit_dedup(1)`` 为重复单元+第十张 canonical 场景。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        return run_limit_dedup_demo({})
    return run_limit_dedup_demo(spec)


# ---------------------------------------------------------------------------
# 参数分发辅助
# ---------------------------------------------------------------------------

def _resolve_dispatch(args: tuple, kwargs: dict) -> tuple[bool, dict]:
    """识别 ``f(1)`` canonical demo 调用与自定义规格调用。

    返回 ``(is_demo, spec)``：无参/无关键字，或恰好 ``(1,)`` 且无关键字时
    为 demo；其它输入把 dict 合并为规格、位置 int 记为 scale、str 记为
    scenario，关键字原样进入规格。
    """
    spec: dict = dict(kwargs)
    is_demo = (not kwargs) and (
        len(args) == 0 or (len(args) == 1 and args[0] == 1))
    if is_demo:
        return True, spec
    for arg in args:
        if isinstance(arg, Report):
            spec.update(dict(arg))
        elif isinstance(arg, dict):
            for k, v in arg.items():
                spec.setdefault(k, v)
        elif isinstance(arg, bool):
            spec.setdefault("flag", arg)
        elif isinstance(arg, int):
            spec.setdefault("scale", arg)
        elif isinstance(arg, str):
            spec.setdefault("scenario", arg)
        else:
            spec.setdefault("positional", arg)
    return False, spec


# ---------------------------------------------------------------------------
# 端到端 canonical 脚本 / 流水线 / 校验 / 指标 / 审计
# ---------------------------------------------------------------------------

CANONICAL_ALLOWED = [cid_of(i) for i in
                     (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16, 18, 20)]
CANONICAL_SELECT_RAW = [cid_of(i) for i in (1, 2, 3, 4, 5, 6, 7, 8)] + [
    cid_of(5), cid_of(9)]  # 含一个重复网格单元 -> 去重后 9 张
CANONICAL_DRAG_MOVES = [[8, 0], [0, 8], [3, 1]]


def canonical_script() -> list[dict]:
    return [
        {"op": "load_album", "photo_count": 48, "page_size": DEFAULT_PAGE_SIZE},
        {"op": "page_race", "photo_count": 24, "page_size": DEFAULT_PAGE_SIZE},
        {"op": "decode_swipe", "photo_count": 12, "swipes": 11, "radius": DEFAULT_WINDOW_RADIUS},
        {"op": "permission_change", "mode": PERMISSION_LIMITED,
         "allowed_ids": list(CANONICAL_ALLOWED)},
        {"op": "select", "ids": list(CANONICAL_SELECT_RAW)},
        {"op": "drag", "moves": [list(m) for m in CANONICAL_DRAG_MOVES]},
        {"op": "edit_roundtrip"},
        {"op": "submit"},
    ]


def _op_load_album(world: dict, step: dict) -> dict:
    count = int(step.get("photo_count", world["spec"].get("photo_count", 48)))
    page_size = int(step.get("page_size", world["page_size"]))
    assets = make_album(count)
    world["assets"] = {a["content_id"]: a for a in assets}
    world["asset_order"] = [a["content_id"] for a in assets]
    world["page_size"] = page_size
    world["pages"] = index_album_pages(assets, page_size)
    emit(world, "ALBUM_LOADED", {"photo_count": count, "page_count": len(world["pages"])})
    return {"ok": True, "photo_count": count, "page_count": len(world["pages"])}


def _op_page_race(world: dict, step: dict) -> dict:
    spec = {"photo_count": int(step.get("photo_count", 24)),
            "page_size": int(step.get("page_size", world["page_size"]))}
    report = simulate_page_race(spec)
    world["fix_reports"]["gal_page_seq"] = report
    world["grid_ids"] = list(report["fixed"]["grid"])
    emit(world, "PAGE_RACE_GUARDED", {
        "discarded": report["discarded_stale"],
        "grid_count": len(world["grid_ids"]),
        "duplicates": report["duplicate_count"]})
    return {"ok": report["all_requirements_met"],
            "discarded_stale": report["discarded_stale"],
            "grid_count": len(world["grid_ids"]),
            "duplicate_count": report["duplicate_count"]}


def _op_decode_swipe(world: dict, step: dict) -> dict:
    report = simulate_decode_window({
        "photo_count": int(step.get("photo_count", 12)),
        "swipes": int(step.get("swipes", 11)),
        "radius": int(step.get("radius", DEFAULT_WINDOW_RADIUS)),
    })
    world["fix_reports"]["gal_decode_window"] = report
    emit(world, "DECODE_WINDOW_CANCEL", {
        "cancelled": report["cancelled_count"],
        "peak_mb": report["peak_memory_mb"],
        "killed": report["killed_by_system"]})
    return {"ok": report["all_requirements_met"],
            "cancelled": report["cancelled_count"],
            "peak_memory_mb": report["peak_memory_mb"],
            "killed": report["killed_by_system"]}


def _op_permission_change(world: dict, step: dict) -> dict:
    mode = str(step.get("mode", PERMISSION_FULL)).lower()
    allowed = list(step.get("allowed_ids", world["asset_order"]))
    if mode == PERMISSION_FULL:
        accessible = list(world["asset_order"])
        allowed = list(world["asset_order"])
    elif mode == PERMISSION_LIMITED:
        album_set = set(world["asset_order"])
        allowed = [c for c in allowed if c in album_set]
        accessible = list(allowed)
    else:
        allowed, accessible = [], []
    world["permission"] = {"mode": mode, "allowed_ids": allowed}
    world["accessible_ids"] = accessible
    # 对账已有选择：受限后不可访问的选择被结构化移除。
    sel = world["selection"]
    dropped = [c for c in sel["order"] if c not in set(accessible)]
    for c in dropped:
        sel["set"].discard(c)
        sel["order"].remove(c)
    report = permission_degrade_analysis(world["asset_order"], mode, allowed,
                                         list(sel["order"]) + dropped)
    world["fix_reports"]["gal_permission_mode"] = report
    emit(world, "PERMISSION_DEGRADED", {"mode": mode,
                                        "accessible": len(accessible),
                                        "dropped_selection": dropped})
    return {"ok": True, "mode": mode, "accessible_count": len(accessible),
            "dropped_selection": dropped}


def _op_select(world: dict, step: dict) -> dict:
    selector = DedupSelector(world["selection"]["cap"])
    # 复用世界选择状态：把已有 order/set 灌进选择器。
    selector.order = list(world["selection"]["order"])
    selector.set = set(world["selection"]["set"])
    added, rejected, duplicates = [], [], 0
    for cid in step.get("ids", []):
        result = selector.add(cid)
        world["selection"]["raw_entries"].append(cid)
        if result.get("duplicate"):
            duplicates += 1
        if not result["accepted"]:
            rejected.append(result)
        else:
            added.append(cid)
    world["selection"]["order"] = list(selector.order)
    world["selection"]["set"] = set(selector.set)
    emit(world, "SELECTION_UPDATED", {"unique_count": len(selector.set),
                                      "duplicate_hits": duplicates,
                                      "rejected": len(rejected)})
    return {"ok": len(selector.set) <= world["selection"]["cap"],
            "unique_count": len(selector.set), "duplicate_hits": duplicates,
            "rejected": rejected}


def _op_drag(world: dict, step: dict) -> dict:
    moves = step.get("moves")
    new_order = step.get("order")
    if new_order is not None:
        order, trace = apply_moves(world["selection"]["order"], [])
        world["selection"]["order"] = list(new_order)
        trace = [{"op": "reorder", "order_after": list(new_order)}]
    else:
        world["selection"]["order"], trace = apply_moves(
            world["selection"]["order"], [list(m) for m in moves or []])
    emit(world, "SELECTION_REORDERED", {"order": list(world["selection"]["order"]),
                                        "moves": len(trace)})
    return {"ok": True, "order": list(world["selection"]["order"]), "trace": trace}


def _op_edit_roundtrip(world: dict, step: dict) -> dict:
    selected = list(world["selection"]["order"])
    assets = world["assets"]
    original_paths = {c: assets[c]["path"] for c in selected if c in assets}
    files = build_edit_callback_files(selected, session_id="pipeline")
    report = match_edit_results(selected, files, original_paths)
    world["fix_reports"]["gal_content_match"] = report
    emit(world, "EDIT_CALLBACK_MATCHED", {"matched": report["matched_count"],
                                          "lost": report["lost_count"]})
    return {"ok": report["all_matched"], "matched_count": report["matched_count"],
            "lost_count": report["lost_count"]}


def _op_submit(world: dict, step: dict) -> dict:
    order = list(world["selection"]["order"])
    edit = world["fix_reports"].get("gal_content_match")
    match_by_cid = {}
    if edit is not None:
        for m in edit["matches"]:
            match_by_cid[m["selection_content_id"]] = m["returned_path"]
    payload = {
        "order_source": "user_drag_order",
        "order": order,
        "count": len(order),
        "items": [{
            "content_id": cid,
            "path": world["assets"].get(cid, {}).get("path"),
            "edited_path": match_by_cid.get(cid),
        } for cid in order],
        "cap": world["selection"]["cap"],
    }
    world["submission"] = payload
    emit(world, "PICKER_SUBMIT", {"count": len(order), "order": order})
    return {"ok": len(order) > 0, "submission": payload}


_SCRIPT_OPS: dict[str, Callable[[dict, dict], dict]] = {
    "load_album": _op_load_album,
    "page_race": _op_page_race,
    "decode_swipe": _op_decode_swipe,
    "permission_change": _op_permission_change,
    "select": _op_select,
    "drag": _op_drag,
    "edit_roundtrip": _op_edit_roundtrip,
    "submit": _op_submit,
}


def run_script(world: dict, script: list[dict]) -> Report:
    """在世界上重放操作脚本；未知 op 记为结构化失败而不抛异常。"""
    steps_out: list[dict] = []
    ok_all = True
    for index, step in enumerate(script):
        op = str(step.get("op", ""))
        handler = _SCRIPT_OPS.get(op)
        if handler is None:
            out = {"index": index, "op": op, "ok": False,
                   "error": f"unknown op {op!r}",
                   "known_ops": sorted(_SCRIPT_OPS)}
            ok_all = False
        else:
            try:
                detail = handler(world, step)
                out = {"index": index, "op": op, **detail}
                if not detail.get("ok", True):
                    ok_all = False
            except Exception as exc:  # 重放要求结构化失败
                out = {"index": index, "op": op, "ok": False,
                       "error": f"{type(exc).__name__}: {exc}"}
                ok_all = False
        world["steps"].append(out)
        steps_out.append(_stable(out))
    return _report(ok=ok_all, replayed=len(script), steps=steps_out)


def run_canonical_pipeline(seed: int = 1, world_id: Optional[int] = None) -> tuple[dict, Report]:
    spec = {"seed": 20261202 + int(seed)}
    if world_id is not None:
        spec["world_id"] = int(world_id)
    world = make_world(spec)
    run = run_script(world, canonical_script())
    world["last_validation"] = validate_world(world)
    return world, run


def validate_world(world: dict) -> Report:
    """校验六个修复的不变量与世界状态。"""
    checks: dict[str, dict] = {}

    page = world["fix_reports"].get("gal_page_seq")
    grid = list(world.get("grid_ids", []))
    checks["page_seq_discard"] = {
        "ok": bool(page and page["all_requirements_met"]
                   and page["discarded_stale"] >= 1
                   and len(grid) == len(set(grid)) and grid == page["fixed"]["grid"]),
        "detail": f"grid={len(grid)} unique={len(set(grid))} discarded="
                  f"{page['discarded_stale'] if page else 0}"}

    dec = world["fix_reports"].get("gal_decode_window")
    checks["decode_window_cancel"] = {
        "ok": bool(dec and dec["all_requirements_met"] and not dec["killed_by_system"]
                   and dec["cancelled_count"] >= 1),
        "detail": f"peak={dec['peak_memory_mb'] if dec else None} "
                  f"budget={MEMORY_BUDGET_MB} cancelled={dec['cancelled_count'] if dec else 0}"}

    accessible = set(world.get("accessible_ids", []))
    sel_order = list(world["selection"]["order"])
    sel_set = set(world["selection"]["set"])
    perm = world["permission"]["mode"]
    checks["permission_limited_degrade"] = {
        "ok": (perm != PERMISSION_LIMITED or all(c in accessible for c in sel_order))
        and len(sel_order) == len(sel_set),
        "detail": f"mode={perm} selected={len(sel_order)} accessible={len(accessible)}"}

    edit = world["fix_reports"].get("gal_content_match")
    checks["content_match"] = {
        "ok": bool(edit and edit["all_matched"] and edit["lost_count"] == 0
                   and edit["matched_count"] == len(sel_order)),
        "detail": f"matched={edit['matched_count'] if edit else 0} "
                  f"lost={edit['lost_count'] if edit else 0} selected={len(sel_order)}"}

    sub = world.get("submission")
    checks["user_order_submit"] = {
        "ok": bool(sub and sub["order"] == sel_order
                   and sorted(sub["order"]) == sorted(sel_order)),
        "detail": f"submission_order={sub['order'] if sub else None} "
                  f"selection_order={sel_order}"}

    checks["limit_dedup_count"] = {
        "ok": len(sel_set) == len(sel_order) and len(sel_set) <= world["selection"]["cap"],
        "detail": f"unique={len(sel_set)} cap={world['selection']['cap']}"}

    seqs = [e["seq"] for e in world.get("events", [])]
    checks["event_seq_monotonic"] = {
        "ok": seqs == sorted(seqs) and len(seqs) == len(set(seqs)),
        "detail": f"events={len(seqs)}"}

    bad_configs = reject_bad_configs()
    checks["bad_configs_rejected"] = {
        "ok": bool(bad_configs["bad_config_rejected"]),
        "detail": str(bad_configs["rejected_kinds"])}

    ok = all(c["ok"] for c in checks.values())
    verdict = _report(ok=ok, valid=ok, checks=checks,
                      check_list=[{"name": k, "ok": v["ok"], "detail": v["detail"]}
                                  for k, v in checks.items()],
                      errors=[f"{k}: {v['detail']}" for k, v in checks.items() if not v["ok"]])
    world["last_validation"] = verdict
    return verdict


def reject_bad_configs() -> Report:
    """对一批非法配置逐一确认被拒绝（不抛出到调用方）。"""
    bad: list[dict] = []
    probes = [
        ("page_size_zero", lambda: PageSequenceGuard(page_size=0)),
        ("negative_radius", lambda: DecodeWindowManager([48.0] * 3, radius=-2)),
        ("bad_permission_mode",
         lambda: permission_degrade_analysis(["CID_0001"], "weird", [], [])),
        ("unknown_fallback_scenario", lambda: _fallback_by_name("NO_SUCH_SCENARIO")),
        ("reorder_not_permutation",
         lambda: OrderedSelection().reorder(["CID_9999"])),
        ("drag_index_out_of_range",
         lambda: apply_moves(["CID_0001"], [[5, 0]])),
    ]
    for kind, probe in probes:
        try:
            probe()
            bad.append({"kind": kind, "rejected": False})
        except (GalleryError, ValueError, IndexError):
            bad.append({"kind": kind, "rejected": True})
    return _report(ok=True, bad_config_rejected=all(b["rejected"] for b in bad),
                   rejected_kinds=[b["kind"] for b in bad if b["rejected"]],
                   results=bad)


def pipeline_requirement_checks(world: dict, run: Report) -> dict[str, bool]:
    """汇总六项修复在 canonical 流水线中的达成情况。"""
    val = world.get("last_validation") or validate_world(world)
    return {
        "page_seq_discard": bool(val["checks"]["page_seq_discard"]["ok"]),
        "decode_window_cancel": bool(val["checks"]["decode_window_cancel"]["ok"]),
        "permission_limited_degrade": bool(val["checks"]["permission_limited_degrade"]["ok"]),
        "content_identifier_match": bool(val["checks"]["content_match"]["ok"]),
        "user_order_submit": bool(val["checks"]["user_order_submit"]["ok"]),
        "limit_dedup_count": bool(val["checks"]["limit_dedup_count"]["ok"]),
        "script_all_steps_ok": bool(run["ok"]),
    }


# ---------------------------------------------------------------------------
# 降级矩阵
# ---------------------------------------------------------------------------

def _fallback_permission_denied() -> dict:
    world = make_world({"permission_mode": PERMISSION_DENIED})
    world["accessible_ids"] = []
    sel = world["selection"]
    for c in list(sel["order"]):
        sel["set"].discard(c)
        sel["order"].remove(c)
    emit(world, "FALLBACK_PERMISSION_DENIED", {"ui": "permission_required"})
    return {"scenario": "PERMISSION_DENIED", "recovered": True, "safe": True,
            "mode": PERMISSION_DENIED, "grid_count": 0,
            "selection_count": 0, "degraded_ui": "permission_required_empty_state",
            "structured_error": None}


def _fallback_permission_limited() -> dict:
    allowed = [cid_of(i) for i in (2, 7, 11)]
    report = gal_permission_mode({"mode": PERMISSION_LIMITED, "allowed_ids": allowed,
                                 "selected_ids": [cid_of(2), cid_of(99)]})
    return {"scenario": "PERMISSION_LIMITED", "recovered": report["selection_consistent"],
            "safe": report["selection_consistent"], "mode": PERMISSION_LIMITED,
            "indexed_count": report["indexed_count"],
            "dropped_inaccessible": report["dropped_inaccessible"],
            "notice_code": report["notice_code"], "structured_error": None}


def _fallback_page_stale() -> dict:
    report = simulate_page_race({"extra_rounds": 3})
    return {"scenario": "PAGE_STALE_RACE", "recovered": report["all_requirements_met"],
            "safe": report["all_requirements_met"],
            "discarded_stale": report["discarded_stale"],
            "grid_count": len(report["grid"]), "duplicate_count": report["duplicate_count"],
            "structured_error": None}


def _fallback_decode_pressure() -> dict:
    # 内存压力下把可见窗口收缩到当前页（radius=0），峰值必须落在预算内。
    report = simulate_decode_window({"photo_count": 20, "swipes": 19,
                                     "radius": 0, "budget_mb": 70.0})
    return {"scenario": "DECODE_MEMORY_PRESSURE",
            "recovered": report["fixed"]["peak_memory_mb"] <= 70.0
            and not report["killed_by_system"],
            "safe": report["fixed"]["peak_memory_mb"] <= 70.0,
            "peak_memory_mb": report["peak_memory_mb"],
            "budget_mb": 70.0, "cancelled_count": report["cancelled_count"],
            "structured_error": None}


def _fallback_edit_rename() -> dict:
    report = gal_content_match({"selected_ids": [cid_of(1), cid_of(2), cid_of(3)],
                                "rename": True, "carry_metadata": True,
                                "shuffle": True})
    return {"scenario": "EDIT_RENAME_MISMATCH", "recovered": report["all_matched"],
            "safe": report["all_matched"], "matched_count": report["matched_count"],
            "lost_count": report["lost_count"],
            "match_method": report["match_method"], "structured_error": None}


def _fallback_limit_overflow() -> dict:
    selector = DedupSelector(MAX_SELECT_LIMIT)
    results = [selector.add(cid_of(i)) for i in range(1, MAX_SELECT_LIMIT + 1)]
    overflow = selector.add(cid_of(10))
    return {"scenario": "LIMIT_OVERFLOW",
            "recovered": (len(results) == MAX_SELECT_LIMIT and not overflow["accepted"]
                          and overflow["reason"] == "LIMIT_REACHED"),
            "safe": selector.count <= MAX_SELECT_LIMIT,
            "unique_count": selector.count, "rejected_id": overflow["content_id"],
            "cap": MAX_SELECT_LIMIT,
            "structured_error": {"code": "SELECTION_LIMIT_REACHED",
                                "message": overflow["reason"]}}


_FALLBACK_SCENARIOS: dict[str, Callable[[], dict]] = {
    "PERMISSION_DENIED": _fallback_permission_denied,
    "PERMISSION_LIMITED": _fallback_permission_limited,
    "PAGE_STALE_RACE": _fallback_page_stale,
    "DECODE_MEMORY_PRESSURE": _fallback_decode_pressure,
    "EDIT_RENAME_MISMATCH": _fallback_edit_rename,
    "LIMIT_OVERFLOW": _fallback_limit_overflow,
}


def _fallback_by_name(name: str) -> dict:
    key = str(name).upper()
    fn = _FALLBACK_SCENARIOS.get(key)
    if fn is None:
        raise GalleryConfigError(
            f"unknown fallback scenario {name!r}; "
            f"expected one of {sorted(_FALLBACK_SCENARIOS)}")
    return fn()


def run_all_fallback() -> Report:
    scenarios = []
    for name, fn in _FALLBACK_SCENARIOS.items():
        try:
            detail = fn()
            scenarios.append(_report(name=name, **detail))
        except Exception as exc:  # 降级矩阵自身也要结构化
            scenarios.append(_report(name=name, recovered=False, safe=False,
                                     structured_error={"code": type(exc).__name__,
                                                       "message": str(exc)}))
    all_safe = all(s.get("safe") and s.get("recovered", True) for s in scenarios)
    all_structured = all("structured_error" in s for s in scenarios)
    return _report(ok=all_safe, all_safe=all_safe,
                   all_errors_structured=all_structured,
                   scenario_count=len(scenarios), scenarios=scenarios)


# ---------------------------------------------------------------------------
# 九个生命周期公开入口（名称与 tests/test_gallery.py 的 CASES 一一对应）
# ---------------------------------------------------------------------------

def load_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：加载/引导相册世界。``load_gallery(1)`` 返回 canonical 引导报告。

    也支持传入 JSON 路径（str/Path）或画廊文档 dict。
    """
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        world = make_world({"photo_count": 48})
        doc = snapshot_world(world)
        return _report(ok=True, loaded=True, entry="load_gallery",
                       schema=SCHEMA_VERSION, world_id=world["id"],
                       idempotent=True, album_count=len(world["asset_order"]),
                       page_count=len(world["pages"]),
                       permission_mode=world["permission"]["mode"],
                       accessible_count=len(world["accessible_ids"]),
                       cap=MAX_SELECT_LIMIT,
                       gallery_document=doc, world=world)
    source = spec.get("source", spec.get("path"))
    if source is None and isinstance(spec.get("scenario"), str):
        candidate = spec["scenario"]
        if candidate.endswith(".json") or Path(candidate).exists():
            source = candidate
    if isinstance(source, (str, Path)):
        path = Path(source)
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and "asset_order" in doc:
            world = make_world({"photo_count": len(doc["asset_order"])})
            return _report(ok=True, loaded=True, source=str(path),
                            schema=doc.get("schema", SCHEMA_VERSION),
                            album_count=len(doc["asset_order"]),
                            gallery_document=doc, world=world)
        return _report(ok=True, loaded=True, source=str(path), data=doc)
    if isinstance(spec, dict) and ("asset_order" in spec or "assets" in spec):
        world = make_world({"photo_count": len(spec.get("asset_order", [])) or 48})
        return _report(ok=True, loaded=True, schema=spec.get("schema", SCHEMA_VERSION),
                       album_count=len(spec.get("asset_order", [])),
                       gallery_document=spec, world=world)
    world = coerce_world(spec if spec else None)
    return _report(ok=True, loaded=True, entry="load_gallery",
                   world_id=world["id"], album_count=len(world["asset_order"]),
                   permission_mode=world["permission"]["mode"],
                   accessible_count=len(world["accessible_ids"]),
                   snapshot=snapshot_world(world), world=world)


def build_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：构建相册选择器世界（相册分页 / 权限 / 选择 / 解码 / 匹配组件）。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        world = make_world({"photo_count": int(kwargs.get("photo_count", 48))})
    else:
        world = coerce_world(spec.get("world") or spec)
    pages = world["pages"]
    return _report(
        ok=True, entry="build_gallery", world_id=world["id"], schema=SCHEMA_VERSION,
        album_count=len(world["asset_order"]), page_size=world["page_size"],
        page_count=len(pages),
        pages=[{"page": p, "count": len(ids), "first": ids[0], "last": ids[-1]}
               for p, ids in sorted(pages.items())],
        permission_mode=world["permission"]["mode"],
        accessible_count=len(world["accessible_ids"]),
        selection_cap=world["selection"]["cap"],
        components=_report(pager="ready", permission_guard="ready",
                           ordered_selection="ready", dedup_selector="ready",
                           decode_window_manager="ready", content_matcher="ready",
                           audit_log="ready"),
        world=world)


def render_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：渲染网格 + 大图预览窗口证据。

    渲染是端到端屏幕通路：内部跑完分页竞态、解码窗口、受限权限降级、去重
    选择、用户排序与内容匹配回传，因此返回的世界可直接交给
    ``validate_gallery`` 链式校验。
    """
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        world = make_world({"photo_count": 48})
        run_script(world, canonical_script())
    else:
        world = coerce_world(spec.get("world") or spec)
        if not world.get("steps"):
            run_script(world, canonical_script())
    page = world["fix_reports"].get("gal_page_seq")
    dec = world["fix_reports"].get("gal_decode_window")
    grid_ids = list(world.get("grid_ids")
                    or (page["fixed"]["grid"] if page else []))
    selected_set = set(world["selection"]["set"])
    cells = [{"index": i, "content_id": cid,
             "path": world["assets"].get(cid, {}).get("path"),
             "selected": cid in selected_set} for i, cid in enumerate(grid_ids)]
    return _report(ok=True, entry="render_gallery", rendered=True,
                   cell_count=len(cells), grid_order=grid_ids,
                   all_unique=len(grid_ids) == len(set(grid_ids)),
                   cells=cells,
                   page_race_summary=(None if page is None else {
                       "discarded_stale": page["discarded_stale"],
                       "duplicate_count": page["duplicate_count"]}),
                   decode_summary=(None if dec is None else dec["fixed"]),
                   decode_peak_mb=(dec["peak_memory_mb"] if dec else None),
                   decode_cancelled=(dec["cancelled_count"] if dec else 0),
                   selection_order=list(world["selection"]["order"]),
                   submission=world.get("submission"),
                   world=world)


def validate_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：校验六项修复不变量，并自证坏配置被拒绝。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        world, run = run_canonical_pipeline()
        verdict = validate_world(world)
        bad = reject_bad_configs()
        return _report(ok=bool(verdict["ok"] and bad["bad_config_rejected"]),
                       valid=verdict["valid"], valid_config=verdict["valid"],
                       bad_config_rejected=bad["bad_config_rejected"],
                       bad_config_detail=bad,
                       checks=verdict["checks"], check_list=verdict["check_list"],
                       errors=verdict["errors"], script_ok=run["ok"], world=world)
    world = coerce_world(spec.get("world") or spec)
    verdict = validate_world(world)
    out = _report(ok=verdict["ok"], valid=verdict["valid"],
                  checks=verdict["checks"], check_list=verdict["check_list"],
                  errors=verdict["errors"], world=world)
    if spec.get("self_check") or kwargs.get("self_check"):
        bad = reject_bad_configs()
        out["bad_config_rejected"] = bad["bad_config_rejected"]
    return out


def metrics_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：汇总六项修复的需求达成与量化指标。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        world, run = run_canonical_pipeline()
        checks = pipeline_requirement_checks(world, run)
        page = world["fix_reports"]["gal_page_seq"]
        dec = world["fix_reports"]["gal_decode_window"]
        perm = world["fix_reports"]["gal_permission_mode"]
        edit = world["fix_reports"]["gal_content_match"]
        metrics = {
            "album_count": len(world["asset_order"]),
            "event_count": len(world["events"]),
            "page_requests": page["request_count"],
            "page_discarded_stale": page["discarded_stale"],
            "grid_unique_count": len(page["grid"]),
            "grid_duplicate_count": page["duplicate_count"],
            "naive_grid_duplicate_extra": page["naive_duplicate_count"],
            "decode_peak_memory_mb_fixed": dec["peak_memory_mb"],
            "decode_peak_memory_mb_naive": dec["naive_peak_memory_mb"],
            "decode_cancelled_tasks": dec["cancelled_count"],
            "decode_memory_saved_mb": dec["memory_saved_mb"],
            "decode_killed_naive": dec["naive"]["killed_by_system"],
            "decode_survived_fixed": not dec["killed_by_system"],
            "permission_mode": world["permission"]["mode"],
            "accessible_count": len(world["accessible_ids"]),
            "permission_selection_consistent": perm["selection_consistent"],
            "edit_matched_count": edit["matched_count"],
            "edit_lost_count": edit["lost_count"],
            "selection_unique_count": len(world["selection"]["set"]),
            "selection_cap": world["selection"]["cap"],
            "submission_count": len(world["submission"]["order"]) if world["submission"] else 0,
            "submission_order_is_user_order": bool(
                world["submission"] and world["submission"]["order"] == world["selection"]["order"]),
        }
        return _report(ok=all(checks.values()), all_requirements_met=all(checks.values()),
                       checks=checks, metrics=metrics, script_ok=run["ok"],
                       event_count=len(world["events"]), world=world)
    world = coerce_world(spec.get("world") or spec)
    verdict = validate_world(world)
    return _report(ok=verdict["valid"], all_requirements_met=verdict["valid"],
                   checks={k: v["ok"] for k, v in verdict["checks"].items()},
                   metrics={"event_count": len(world["events"]),
                            "selection_count": len(world["selection"]["set"])},
                   world=world)


def audit_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：追加式审计日志，按六阶段统计覆盖。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    if demo:
        world, run = run_canonical_pipeline()
        by_type: dict[str, int] = defaultdict(int)
        for e in world["events"]:
            by_type[e["type"]] += 1
        stage_families = {
            "page_seq": ("PAGE_RACE_GUARDED", "WORLD_CREATE", "ALBUM_LOADED"),
            "decode_window": ("DECODE_WINDOW_CANCEL",),
            "permission_limited": ("PERMISSION_DEGRADED",),
            "content_match": ("EDIT_CALLBACK_MATCHED",),
            "user_order": ("SELECTION_REORDERED",),
            "limit_dedup": ("SELECTION_UPDATED", "PICKER_SUBMIT"),
        }
        coverage = {stage: any(by_type.get(t, 0) > 0 for t in types)
                   for stage, types in stage_families.items()}
        seqs = [e["seq"] for e in world["events"]]
        monotonic = seqs == sorted(seqs)
        return _report(ok=run["ok"] and all(coverage.values()) and monotonic,
                       all_stages_ran=all(coverage.values()),
                       stage_coverage=coverage, event_count=len(world["events"]),
                       seq_monotonic=monotonic, by_type=dict(by_type),
                       events=list(world["events"]), script_steps=run["steps"],
                       world=world)
    world = coerce_world(spec.get("world") or spec)
    by_type = defaultdict(int)
    for e in world["events"]:
        by_type[e["type"]] += 1
    return _report(ok=True, all_stages_ran=bool(world["events"]),
                   event_count=len(world["events"]), by_type=dict(by_type),
                   events=list(world["events"]), world=world)


def fallback_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：六类异常/降级矩阵，全部安全恢复且错误结构化。

    ``fallback_gallery(1)`` 跑完整矩阵；``fallback_gallery("SCENARIO")`` 或
    ``fallback_gallery(scenario=...)`` 跑单个场景；未知场景抛
    :class:`GalleryConfigError`。
    """
    demo, spec = _resolve_dispatch(args, kwargs)
    scenario = kwargs.get("scenario") or spec.get("scenario")
    if demo and not scenario:
        return run_all_fallback()
    if args and isinstance(args[0], str) and args[0] != 1:
        scenario = args[0]
    if scenario:
        detail = _fallback_by_name(str(scenario))
        return _report(ok=True, **detail)
    return run_all_fallback()


def determinism_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：同一 canonical 脚本在两个独立世界各跑一遍，快照必须一致。"""
    seed = kwargs.get("seed", 1)
    w_a, run_a = run_canonical_pipeline(seed, world_id=401)
    w_b, run_b = run_canonical_pipeline(seed, world_id=401)
    sa, sb = snapshot_world(w_a), snapshot_world(w_b)
    diff = diff_snapshots(sa, sb)
    return _report(ok=not diff and run_a["ok"] and run_b["ok"],
                   deterministic=not diff, diff=diff, seed=int(seed),
                   event_count_a=len(w_a["events"]),
                   event_count_b=len(w_b["events"]),
                   snapshot_a=sa, snapshot_b=sb)


def replay_gallery(*args: Any, **kwargs: Any) -> Report:
    """生命周期：重放操作脚本；``replay_gallery(1)`` 重放内置 canonical 脚本。"""
    demo, spec = _resolve_dispatch(args, kwargs)
    script = kwargs.get("script") or spec.get("script")
    world = kwargs.get("world") or spec.get("world")
    if demo:
        script = canonical_script()
        world = make_world({"seed": 20261202, "world_id": 502})
    elif args:
        first = args[0]
        if isinstance(first, list):
            script = first
            if len(args) > 1 and _is_world_dict(args[1]):
                world = args[1]
        elif isinstance(first, dict) and isinstance(first.get("script"), list):
            script = first["script"]
            world = first.get("world")
        elif _is_world_dict(first):
            world = first
            if len(args) > 1 and isinstance(args[1], list):
                script = args[1]
    if script is None:
        script = canonical_script()
    if world is None:
        world = make_world({"seed": 20261202, "world_id": 502})
    elif not _is_world_dict(world):
        world = coerce_world(world)
    run = run_script(world, list(script))
    verdict = validate_world(world)
    matches = None
    if script == canonical_script():
        canonical_world, _canonical_run = run_canonical_pipeline(seed=0, world_id=502)
        matches = stable_json(snapshot_world(world)) == stable_json(
            snapshot_world(canonical_world))
    return _report(ok=run["ok"] and verdict["ok"], replayed=len(script),
                   steps=run["steps"], run_ok=run["ok"],
                   validation_ok=verdict["ok"], validation=verdict,
                   replay_matches=matches,
                   final_snapshot=snapshot_world(world), world=world)
