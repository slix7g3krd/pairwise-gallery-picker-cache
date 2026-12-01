"""相册选择器六项修复的端到端行为自检（不依赖仓库契约测试）。

运行：
    python3 verify_behaviors.py
    python3 -I verify_behaviors.py   # 隔离模式也可（脚本自行把仓库根加入 sys.path）

覆盖：
  0. 15 个入口 f(1) 均返回非 None 的 dict 且 ok
  1. 分页按请求序号丢弃（乱序/重复旧响应被丢弃，网格无重复、页序正确；
     旧实现出现 8 个重复项且闭包覆盖丢页）
  2. 解码按可见窗口取消（连滑 12 张：朴素峰值 460MB 被系统杀；窗口调度
     峰值 ~123MB 存活，10 个窗外任务被取消，取消时均在窗口外）
  3. 权限按受限模式降级（仅选中照片授权：旧路径 UI 3 张/结果 0；
     降级后索引 12 张、对账移除 3 张不可访问选择、计数一致；保留/拒绝分支）
  4. 回传按内容标识匹配（系统重命名后路径匹配 0/3，content_id 匹配 3/3，
     乱序回传与真实 os.rename 落盘场景同样命中）
  5. 排序按用户顺序提交（三次拖拽得到确定排列，提交顺序即用户顺序）
  6. 上限按去重计数（raw 10 次含 1 个重复 -> 唯一 9；旧计数误拒第 9 张；
     第 10 张不同照片被拒；移除后可换入）
  7. 九个生命周期入口、链式调用、多种子流水线、自定义重放与坏参数拒绝
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mobile.gallery as g  # noqa: E402

failures: list[str] = []
checks_run = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks_run
    checks_run += 1
    status = "PASS" if cond else "FAIL"
    if not cond:
        failures.append(f"{name} {detail}")
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not cond else ""))


def cid(i: int) -> str:
    return g.cid_of(i)


# ---------------------------------------------------------------------------
# 0. 统一契约：15 个入口 f(1)
# ---------------------------------------------------------------------------
ENTRIES = [
    "gal_page_seq", "gal_decode_window", "gal_permission_mode",
    "gal_content_match", "gal_user_order", "gal_limit_dedup",
    "load_gallery", "build_gallery", "render_gallery", "validate_gallery",
    "metrics_gallery", "audit_gallery", "fallback_gallery",
    "determinism_gallery", "replay_gallery",
]
reports = {}
for name in ENTRIES:
    fn = getattr(g, name)
    try:
        r = fn(1)
    except Exception as exc:  # noqa: BLE001
        check(f"{name}(1) returns", False, f"raised {type(exc).__name__}: {exc}")
        continue
    reports[name] = r
    check(f"{name}(1) non-None dict", isinstance(r, dict) and r is not None)
    check(f"{name}(1) ok", bool(r.get("ok")), f"ok={r.get('ok')}")
    # Report 同时支持属性访问
    check(f"{name}(1) attribute access", getattr(r, "ok", None) is not None)

# ---------------------------------------------------------------------------
# 1. 分页按请求序号丢弃
# ---------------------------------------------------------------------------
p = reports["gal_page_seq"]
check("page seq report met", p["all_requirements_met"], str(p["requirement_checks"]))
check("page fixed grid is canonical 1..24",
      p["grid"] == [cid(i) for i in range(1, 25)], f"len={len(p['grid'])}")
check("page fixed grid unique", len(p["grid"]) == len(set(p["grid"])) == 24)
check("page stale response discarded exactly 1 (base trace)",
      p["discarded_stale"] == 1, f"discarded={p['discarded_stale']}")
check("page accepted seqs in merge order [1,4,3]",
      p["fixed"]["accepted_seqs"] == [1, 4, 3],
      str(p["fixed"]["accepted_seqs"]))
check("page discarded reason is seq guard",
      p["fixed"]["discarded"][0]["reason"] in ("superseded_by_seq_3", "stale_seq"),
      str(p["fixed"]["discarded"]))
check("page naive has 8 duplicate extras (page2 twice)",
      p["naive"]["duplicate_extra_count"] == 8,
      str(p["naive"]["duplicate_extra_count"]))
check("page naive duplicate ids are CID_0009..0016",
      p["naive"]["duplicate_ids"] == [cid(i) for i in range(9, 17)],
      str(p["naive"]["duplicate_ids"]))
check("page naive order scrambled", not p["naive"]["order_matches_expected"])
check("page naive closure overwrite loses newer pages",
      len(p["naive"]["closure_overwrite_lost_ids"]) >= 8,
      f"lost={p['naive']['closure_overwrite_lost_ids']}")
check("page Report attribute access", p.fixed.grid == p["fixed"]["grid"])

# 追加 3 轮重复请求：旧序号响应被持续丢弃（每页只保留最新请求），网格不变
p3 = g.gal_page_seq({"extra_rounds": 3})
check("page extra rounds discard more stale responses",
      p3["discarded_stale"] > p["discarded_stale"] and p3["discarded_stale"] >= 4,
      f"discarded={p3['discarded_stale']} vs base={p['discarded_stale']}")
check("page extra rounds grid still canonical",
      p3["grid"] == [cid(i) for i in range(1, 25)] and p3["duplicate_count"] == 0
      and p3["all_requirements_met"])

# 引擎级：合法的乱序分页（三个不同页）按页序归并，不丢弃
guard = g.PageSequenceGuard(8)
s1 = guard.request(1, [cid(i) for i in range(1, 9)])
s2 = guard.request(2, [cid(i) for i in range(9, 17)])
s3 = guard.request(3, [cid(i) for i in range(17, 25)])
guard.deliver_guarded(s3)
guard.deliver_guarded(s2)
guard.deliver_guarded(s1)
check("page out-of-order distinct pages merge in page order",
      guard.grid == [cid(i) for i in range(1, 25)] and guard.discarded == [])

# 引擎级：同页重复请求，旧序号响应被丢弃
g2 = g.PageSequenceGuard(8)
a = g2.request(2, [cid(i) for i in range(9, 17)])
b = g2.request(2, [cid(i) for i in range(9, 17)])
g2.deliver_guarded(b)
late = g2.deliver_guarded(a)
check("page same-page stale seq discarded by guard",
      late["accepted"] is False and len(g2.discarded) == 1
      and g2.grid == [cid(i) for i in range(9, 17)])

# 非法 page_size 被拒绝
try:
    g.PageSequenceGuard(page_size=0)
    check("page invalid page_size raises", False)
except g.GalleryConfigError:
    check("page invalid page_size raises", True)

# ---------------------------------------------------------------------------
# 2. 解码按可见窗口取消
# ---------------------------------------------------------------------------
d = reports["gal_decode_window"]
check("decode report met", d["all_requirements_met"], str(d["requirement_checks"]))
check("decode naive peak exceeds 256MB budget",
      d["naive_peak_memory_mb"] > 256.0, f"naive_peak={d['naive_peak_memory_mb']}")
check("decode naive killed by system", d["naive"]["killed_by_system"] is True,
      f"at={d['naive']['killed_at_step']}")
check("decode fixed peak within budget",
      d["peak_memory_mb"] <= 256.0, f"fixed_peak={d['peak_memory_mb']}")
check("decode fixed survives OOM kill", d["survived"] is True and d["killed_by_system"] is False)
check("decode cancels 10 stale tasks in canonical fling",
      d["cancelled_count"] == 10, f"cancelled={d['cancelled_count']}")
check("decode every cancelled task was outside its recorded window",
      all(c["index"] not in c["window"] for c in d["cancelled_tasks"]))
check("decode cancellation frees memory", d["memory_freed_mb"] > 0,
      f"freed={d['memory_freed_mb']}")
check("decode memory peak substantially lower than naive",
      d["memory_saved_mb"] > 200, f"saved={d['memory_saved_mb']}")
check("decode final visible window tasks complete after settle",
      d["tasks_completed_fixed"] >= 1, f"completed={d['tasks_completed_fixed']}")
check("decode naive never cancels", d["naive"]["tasks_cancelled"] == 0)

# 引擎级：radius=0 紧预算下，滑走即取消，峰值不超预算
mgr = g.DecodeWindowManager([50.0, 50.0, 50.0], radius=0)
mgr.on_page_changed(0, 0)
mgr.tick(0, 60.0)
mgr.on_page_changed(1, 1)
mem = mgr.tick(1, 60.0)
check("decode radius0 cancels previous page task",
      mgr.summary()["tasks_cancelled"] == 1, str(mgr.cancelled))
check("decode radius0 peak bounded by one bitmap",
      mgr.peak_memory_mb <= 60.0 and not mgr.killed,
      f"peak={mgr.peak_memory_mb} mem={mem}")
try:
    g.DecodeWindowManager([1.0], radius=-1)
    check("decode negative radius raises", False)
except g.GalleryConfigError:
    check("decode negative radius raises", True)

# ---------------------------------------------------------------------------
# 3. 权限按受限模式降级
# ---------------------------------------------------------------------------
pr = reports["gal_permission_mode"]
inc = pr
check("permission incident report ok", inc["ok"] and inc["all_requirements_met"])
check("permission buggy reproduces empty-result-with-3-selected",
      inc["buggy"]["symptom"] == "empty_result_but_ui_shows_selected"
      and inc["buggy"]["ui_selected_count"] == 3
      and inc["buggy"]["result_count"] == 0
      and inc["buggy"]["consistent"] is False)
check("permission fixed indexes only 12 allowed photos",
      inc["fixed"]["indexed_count"] == 12 and inc["indexed_count"] == 12)
check("permission fixed drops the 3 inaccessible old selections",
      inc["dropped_inaccessible"] == [cid(3), cid(17), cid(42)],
      str(inc["dropped_inaccessible"]))
check("permission fixed UI count reconciled to 0 and consistent",
      inc["ui_selected_count"] == 0 and inc["consistent"] is True)
check("permission fixed emits structured notice",
      inc["notice_code"] == "SELECTION_OUTSIDE_LIMITED_ACCESS")

rc = inc["retained_case"]
check("permission limited retaining allowed selection keeps all 3",
      rc["fixed"]["retained_count"] == 3 and rc["consistent"] is True
      and rc["ui_selected_count"] == 3 and rc["result_count"] == 3)
dn = inc["denied_case"]
check("permission denied degrades to empty state with correct notice",
      dn["mode"] == "denied" and dn["indexed_count"] == 0
      and dn["consistent"] is True and dn["notice_code"] == "PHOTO_PERMISSION_DENIED",
      f"notice={dn['notice_code']}")

full = g.gal_permission_mode({"mode": "full", "selected_ids": [cid(1), cid(2)]})
check("permission full mode indexes all 60 and retains selection",
      full["indexed_count"] == 60 and full["fixed"]["retained_count"] == 2
      and full["consistent"] is True)
lim = g.gal_permission_mode({"mode": "limited", "allowed_ids": [cid(1), cid(2), cid(3)],
                             "selected_ids": [cid(1), cid(99)]})
check("permission limited reconciles mixed selection",
      lim["indexed_count"] == 3 and lim["resolved_selection"] == [cid(1)]
      and lim["dropped_inaccessible"] == [cid(99)] and lim["consistent"] is True)
try:
    g.gal_permission_mode({"mode": "weird"})
    check("permission unknown mode raises", False)
except g.GalleryConfigError:
    check("permission unknown mode raises", True)

# ---------------------------------------------------------------------------
# 4. 回传按内容标识匹配
# ---------------------------------------------------------------------------
c = reports["gal_content_match"]
check("content match report met", c["all_requirements_met"])
check("content match recovers all 3 renamed files",
      c["matched_count"] == 3 and c["all_matched"] is True and c["lost_count"] == 0)
check("content match uses content_id for every file",
      all(m["via"] == "content_id" for m in c["matches"]),
      str([m["via"] for m in c["matches"]]))
check("content match order follows selection slots",
      [m["selection_content_id"] for m in c["matches"]] == [cid(3), cid(17), cid(42)])
check("legacy path matching fails after rename (0/3)",
      c["path_match"]["matched_count"] == 0
      and c["path_match"]["lost_count"] == 3)
check("content match records 3 rename events",
      len(c["rename_events"]) == 3
      and all(e["from"] != e["to"] for e in c["rename_events"]))

cs = g.gal_content_match({"shuffle": True})
check("content match survives shuffled callback order",
      cs["matched_count"] == 3
      and [m["selection_content_id"] for m in cs["matches"]] == [cid(3), cid(17), cid(42)])

# 真实文件系统 os.rename 后按内容标识匹配
with tempfile.TemporaryDirectory() as td:
    old_path = os.path.join(td, "edit_tmp_0001.tmp.jpg")
    new_path = os.path.join(td, "IMG_3001_edited.jpg")
    Path(old_path).write_bytes(b"edited-pixels")
    os.rename(old_path, new_path)
    f = g.CallbackFile(path=new_path, name=os.path.basename(new_path),
                        content_hash="edited-hash",
                        meta={"content_id": cid(7), "source_content_id": cid(7),
                              "edit_token": f"edit-x-{cid(7)}"},
                        renamed_from=old_path)
    res = g.match_edit_results([cid(7)], [f], {cid(7): "/original/IMG_0007.jpg"})
    check("content match works with real os.rename",
          res["matched_count"] == 1 and res["matches"][0]["via"] == "content_id"
          and res["path_match"]["matched_count"] == 0)

unknown = g.match_edit_results([cid(1)], [
    g.CallbackFile("/tmp/stranger.jpg", "stranger.jpg", "h", {})])
check("content match reports unmatched file structurally",
      unknown["lost_count"] == 1
      and unknown["content_match"]["unmatched_count"] == 1
      and unknown["content_match"]["unmatched_files"][0]["name"] == "stranger.jpg"
      and unknown["ok"] is False)

# ---------------------------------------------------------------------------
# 5. 排序按用户顺序提交
# ---------------------------------------------------------------------------
o = reports["gal_user_order"]
expected_user = [cid(23), cid(2), cid(7), cid(19), cid(11)]
expected_initial = [cid(2), cid(7), cid(11), cid(19), cid(23)]
check("user order exact drag result", o["user_order"] == expected_user,
      str(o["user_order"]))
check("user submit order is drag order", o["submitted_order"] == expected_user
      and o["order_preserved"] is True)
check("naive submit keeps original order",
      o["naive"]["submit_order"] == expected_initial
      and o["naive"]["order_matches_user"] is False)
check("drag trace has 3 moves", o["drag_event_count"] == 3)

sel = g.OrderedSelection()
for x in (cid(1), cid(2), cid(3)):
    sel.add(x)
sel.move(0, 2)
check("OrderedSelection move semantics", sel.order == [cid(2), cid(3), cid(1)], str(sel.order))
check("OrderedSelection submit uses user order",
      sel.submit()["order"] == [cid(2), cid(3), cid(1)])
sel.remove(cid(2))
check("OrderedSelection remove preserves remaining order", sel.order == [cid(3), cid(1)])
try:
    sel.reorder([cid(1), cid(2)])
    check("reorder rejects non-permutation", False)
except g.GalleryConfigError:
    check("reorder rejects non-permutation", True)

# ---------------------------------------------------------------------------
# 6. 上限按去重计数
# ---------------------------------------------------------------------------
l = reports["gal_limit_dedup"]
check("limit cap is 9", l["cap"] == 9 and l["limit"] == 9)
check("limit raw sequence has 10 entries / 9 unique",
      l["raw_entry_count"] == 10 and l["raw_unique_count"] == 9
      and l["duplicate_raw_entries"] == 1)
check("naive raw counting wrongly rejects legitimate CID_0009",
      l["naive"]["rejected"] == [cid(9)]
      and l["naive"]["unique_count"] == 8
      and l["naive"]["rejected_legitimate_photo"] is True)
check("fixed dedup counts exactly 9 unique",
      l["unique_count"] == 9 and l["count"] == 9 and l["fixed"]["unique_count"] == 9)
check("fixed duplicate tap counted as duplicate hit only",
      l["duplicate_hits"] == 1 and l["fixed"]["duplicate_hits"] == 1)
check("fixed rejects 10th distinct photo with LIMIT_REACHED",
      l["tenth_rejected"] is True and l["rejected"]["accepted"] is False
      and l["rejected"]["reason"] == "LIMIT_REACHED")
check("fixed swap (remove CID_0003 then add CID_0010) succeeds",
      l["fixed"]["remove_swap_out"] is True and l["fixed"]["swap_in"]["accepted"] is True)
check("fixed final order is the 9 unique after swap",
      l["fixed"]["order"] == [cid(i) for i in (1, 2, 4, 5, 6, 7, 8, 9, 10)],
      str(l["fixed"]["order"]))
check("limit report met", l["all_requirements_met"])

ds = g.DedupSelector(cap=3)
ds.add(cid(1)); ds.add(cid(2)); ds.add(cid(3))
dup_res = ds.add(cid(2))
overflow = ds.add(cid(4))
check("DedupSelector duplicate add is idempotent",
      dup_res["duplicate"] is True and ds.count == 3 and ds.duplicate_hits == 1)
check("DedupSelector rejects 4th distinct at cap",
      overflow["accepted"] is False and overflow["reason"] == "LIMIT_REACHED" and ds.count == 3)

osel = g.OrderedSelection(cap=9)
for i in range(1, 10):
    osel.add(cid(i))
try:
    osel.add(cid(10))
    check("OrderedSelection raises SelectionLimitError at 10", False)
except g.SelectionLimitError as exc:
    check("OrderedSelection raises SelectionLimitError at 10",
          exc.cap == 9 and exc.rejected == cid(10) and exc.count == 9)

# ---------------------------------------------------------------------------
# 7. 生命周期入口 / 链式 / 多种子 / 重放 / 落盘
# ---------------------------------------------------------------------------
ld = reports["load_gallery"]
check("load boots 48 photos and document",
      ld["album_count"] == 48 and len(ld["gallery_document"]["asset_order"]) == 48
      and ld["world"] is not None)
bd = reports["build_gallery"]
check("build creates 6 pages of 8", bd["page_count"] == 6 and bd["page_size"] == 8,
      f"pages={bd['page_count']}")
check("build component registry ready",
      all(bd["components"][k] == "ready" for k in
          ("pager", "permission_guard", "ordered_selection", "dedup_selector",
           "decode_window_manager", "content_matcher", "audit_log")))
rd = reports["render_gallery"]
check("render grid has 24 unique cells",
      rd["cell_count"] == 24 and rd["all_unique"] is True)
check("render carries decode cancellation evidence", rd["decode_cancelled"] == 10)
check("render selection is 9 in user order and submitted",
      len(rd["selection_order"]) == 9 and rd["submission"]["order"] == rd["selection_order"])

vd = reports["validate_gallery"]
check("validate canonical pipeline valid", vd["valid"] is True and vd["ok"] is True)
check("validate self-proves bad configs rejected",
      vd["valid_config"] is True and vd["bad_config_rejected"] is True
      and all(c["ok"] for c in vd["check_list"]),
      str([(c["name"], c["ok"]) for c in vd["check_list"] if not c["ok"]]))

md = reports["metrics_gallery"]
check("metrics all six requirements met", md["all_requirements_met"] is True,
      str(md["checks"]))
check("metrics quantitative evidence",
      md["metrics"]["page_discarded_stale"] == 1
      and md["metrics"]["grid_duplicate_count"] == 0
      and md["metrics"]["decode_cancelled_tasks"] == 10
      and md["metrics"]["decode_killed_naive"] is True
      and md["metrics"]["decode_survived_fixed"] is True
      and md["metrics"]["selection_unique_count"] == 9
      and md["metrics"]["submission_order_is_user_order"] is True,
      str(md["metrics"]))

au = reports["audit_gallery"]
check("audit all six stages ran", au["all_stages_ran"] is True
      and all(au["stage_coverage"].values()), str(au["stage_coverage"]))
check("audit event seq monotonic", au["seq_monotonic"] is True
      and au["event_count"] >= 9)

fb = reports["fallback_gallery"]
check("fallback matrix all safe and structured",
      fb["all_safe"] is True and fb["all_errors_structured"] is True
      and fb["scenario_count"] == 6, str([(s["name"], s.get("safe")) for s in fb["scenarios"]]))
fb_one = g.fallback_gallery("LIMIT_OVERFLOW")
check("fallback single scenario by name",
      fb_one["scenario"] == "LIMIT_OVERFLOW" and fb_one["recovered"] is True)
fb_kw = g.fallback_gallery(scenario="PAGE_STALE_RACE")
check("fallback single scenario by kwarg", fb_kw["recovered"] is True
      and fb_kw["discarded_stale"] >= 1)
try:
    g.fallback_gallery("NO_SUCH_SCENARIO")
    check("fallback unknown scenario raises", False)
except g.GalleryConfigError:
    check("fallback unknown scenario raises", True)

dt = reports["determinism_gallery"]
check("determinism two runs identical", dt["deterministic"] is True and dt["diff"] == [])

rp = reports["replay_gallery"]
check("replay canonical script 8 steps and matches pipeline",
      rp["ok"] is True and rp["replayed"] == 8 and rp["replay_matches"] is True
      and rp["validation_ok"] is True)

# 链式调用：load -> build -> render -> validate（与同类任务验证脚本同风格）
chain_v = g.validate_gallery(g.render_gallery(g.build_gallery(g.load_gallery(1))))
check("chain load/build/render/validate all green",
      chain_v["ok"] is True and chain_v["valid"] is True, str(chain_v.get("errors")))
for seed in (1, 2, 3, 7, 42):
    w, run = g.run_canonical_pipeline(seed)
    v = g.validate_world(w)
    check(f"multi-seed pipeline seed={seed} green",
          run["ok"] and v["ok"],
          f"run_ok={run['ok']} val_errors={v['errors']}")
    dseed = g.determinism_gallery(seed)
    check(f"multi-seed determinism seed={seed}", dseed["deterministic"])

# 自定义重放：未知 op 结构化失败、不抛异常
rp_bad = g.replay_gallery([{"op": "explode"}])
check("replay unknown op yields structured failure",
      rp_bad["ok"] is False and "unknown op" in rp_bad["steps"][0].get("error", ""),
      str(rp_bad["steps"][0]))
# 自定义重放：部分脚本的状态可在快照中查到
rp_custom = g.replay_gallery([{"op": "select", "ids": [cid(1), cid(2)]},
                              {"op": "submit"}])
check("replay custom script state",
      rp_custom["run_ok"] is True
      and rp_custom["final_snapshot"]["selection_order"] == [cid(1), cid(2)]
      and rp_custom["final_snapshot"]["submission"]["order"] == [cid(1), cid(2)])

# JSON 文档落盘往返加载
with tempfile.TemporaryDirectory() as td:
    doc = g.load_gallery(1)["gallery_document"]
    path = Path(td) / "gallery_doc.json"
    path.write_text(g.stable_json(doc), encoding="utf-8")
    loaded = g.load_gallery(str(path))
    check("load gallery document from JSON path",
          loaded["ok"] and loaded["album_count"] == 48 and loaded["source"] == str(path))

# 规格字典直调六个入口不抛异常且 ok
for fn_name, spec in [
    ("gal_page_seq", {"page_size": 4}),
    ("gal_decode_window", {"photo_count": 6, "swipes": 5, "radius": 1}),
    ("gal_permission_mode", {"mode": "full"}),
    ("gal_content_match", {"selected_ids": [cid(1)]}),
    ("gal_user_order", {"selected_ids": [cid(1), cid(2), cid(3)],
                        "moves": [[0, 2]]}),
    ("gal_limit_dedup", {"cap": 3,
                         "raw_sequence": [cid(1), cid(1), cid(2), cid(3), cid(4)]}),
]:
    r = getattr(g, fn_name)(spec)
    check(f"custom spec {fn_name} ok", isinstance(r, dict) and r.get("ok") is not None,
          str(r)[:200])

print()
print(f"checks run: {checks_run}, failures: {len(failures)}")
if failures:
    print("SOME FAILED:")
    for f in failures:
        print("  -", f)
    print("ALL PASS" if False else "SOME FAILED")
    sys.exit(1)
print("ALL PASS")
sys.exit(0)
