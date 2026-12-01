"""六项修复的 pytest 行为回归（仓库自带 test_gallery.py 仅为契约冒烟）。

这些用例把任务简报中的六个缺陷与修复逐条固化；若评测方替换/追加
test_gallery.py，本文件仍针对 mobile.gallery 的公开契约运行。
"""

import pytest

import mobile.gallery as g


def cid(i: int) -> str:
    return g.cid_of(i)


# ---------------------------------------------------------------------------
# 0. 契约
# ---------------------------------------------------------------------------
ENTRIES = [
    "gal_page_seq", "gal_decode_window", "gal_permission_mode",
    "gal_content_match", "gal_user_order", "gal_limit_dedup",
    "load_gallery", "build_gallery", "render_gallery", "validate_gallery",
    "metrics_gallery", "audit_gallery", "fallback_gallery",
    "determinism_gallery", "replay_gallery",
]


@pytest.mark.parametrize("name", ENTRIES)
def test_entry_1_returns_ok_report(name):
    r = getattr(g, name)(1)
    assert isinstance(r, dict)
    assert r is not None
    assert r.get("ok") is True


def test_report_supports_attribute_access():
    r = g.gal_page_seq(1)
    assert r.fixed.grid == r["fixed"]["grid"]
    assert r.discarded_stale == r["discarded_stale"]


# ---------------------------------------------------------------------------
# 1. 分页按请求序号丢弃
# ---------------------------------------------------------------------------
def test_page_seq_discards_stale_and_keeps_unique_ordered_grid():
    r = g.gal_page_seq(1)
    assert r["all_requirements_met"] is True
    assert r["grid"] == [cid(i) for i in range(1, 25)]
    assert len(r["grid"]) == len(set(r["grid"])) == 24
    assert r["discarded_stale"] == 1
    assert r["fixed"]["accepted_seqs"] == [1, 4, 3]


def test_page_seq_naive_race_exhibits_duplicates_and_overwrite():
    r = g.gal_page_seq(1)
    assert r["naive"]["duplicate_extra_count"] == 8
    assert r["naive"]["duplicate_ids"] == [cid(i) for i in range(9, 17)]
    assert r["naive"]["order_matches_expected"] is False
    assert len(r["naive"]["closure_overwrite_lost_ids"]) >= 8


def test_page_seq_extra_rounds_still_clean():
    r = g.gal_page_seq({"extra_rounds": 3})
    assert r["discarded_stale"] > 1
    assert r["grid"] == [cid(i) for i in range(1, 25)]
    assert r["duplicate_count"] == 0


def test_page_guard_merges_out_of_order_distinct_pages():
    guard = g.PageSequenceGuard(8)
    s1 = guard.request(1, [cid(i) for i in range(1, 9)])
    s2 = guard.request(2, [cid(i) for i in range(9, 17)])
    s3 = guard.request(3, [cid(i) for i in range(17, 25)])
    guard.deliver_guarded(s3)
    guard.deliver_guarded(s2)
    guard.deliver_guarded(s1)
    assert guard.grid == [cid(i) for i in range(1, 25)]
    assert guard.discarded == []


# ---------------------------------------------------------------------------
# 2. 解码按可见窗口取消
# ---------------------------------------------------------------------------
def test_decode_window_cancels_stale_tasks_and_survives():
    r = g.gal_decode_window(1)
    assert r["all_requirements_met"] is True
    assert r["naive_peak_memory_mb"] > g.MEMORY_BUDGET_MB
    assert r["naive"]["killed_by_system"] is True
    assert r["peak_memory_mb"] <= g.MEMORY_BUDGET_MB
    assert r["survived"] is True
    assert r["cancelled_count"] == 10
    assert all(c["index"] not in c["window"] for c in r["cancelled_tasks"])
    assert r["tasks_completed_fixed"] >= 1


def test_decode_window_radius_zero_bounded():
    mgr = g.DecodeWindowManager([50.0, 50.0, 50.0], radius=0)
    mgr.on_page_changed(0, 0)
    mgr.tick(0, 60.0)
    mgr.on_page_changed(1, 1)
    mgr.tick(1, 60.0)
    assert mgr.summary()["tasks_cancelled"] == 1
    assert mgr.peak_memory_mb <= 60.0
    assert mgr.killed is False


# ---------------------------------------------------------------------------
# 3. 权限按受限模式降级
# ---------------------------------------------------------------------------
def test_permission_limited_incident_reconciles():
    r = g.gal_permission_mode(1)
    inc = r
    assert inc["buggy"]["symptom"] == "empty_result_but_ui_shows_selected"
    assert inc["buggy"]["ui_selected_count"] == 3
    assert inc["buggy"]["result_count"] == 0
    assert inc["buggy"]["consistent"] is False
    assert inc["fixed"]["indexed_count"] == 12
    assert inc["dropped_inaccessible"] == [cid(3), cid(17), cid(42)]
    assert inc["ui_selected_count"] == 0
    assert inc["consistent"] is True


def test_permission_limited_retains_allowed_selection():
    r = g.gal_permission_mode(1)["retained_case"]
    assert r["fixed"]["retained_count"] == 3
    assert r["consistent"] is True
    assert r["ui_selected_count"] == 3


def test_permission_denied_safe_empty():
    r = g.gal_permission_mode(1)["denied_case"]
    assert r["mode"] == "denied"
    assert r["indexed_count"] == 0
    assert r["notice_code"] == "PHOTO_PERMISSION_DENIED"
    assert r["consistent"] is True


def test_permission_full_mode_indexes_all():
    r = g.gal_permission_mode({"mode": "full", "selected_ids": [cid(1)]})
    assert r["indexed_count"] == 60
    assert r["resolved_selection"] == [cid(1)]


# ---------------------------------------------------------------------------
# 4. 回传按内容标识匹配
# ---------------------------------------------------------------------------
def test_content_match_after_rename():
    r = g.gal_content_match(1)
    assert r["matched_count"] == 3
    assert r["all_matched"] is True
    assert {m["via"] for m in r["matches"]} == {"content_id"}
    assert [m["selection_content_id"] for m in r["matches"]] == [cid(3), cid(17), cid(42)]
    assert r["path_match"]["matched_count"] == 0
    assert r["path_match"]["lost_count"] == 3
    assert len(r["rename_events"]) == 3


def test_content_match_shuffled_order():
    r = g.gal_content_match({"shuffle": True})
    assert r["matched_count"] == 3
    assert [m["selection_content_id"] for m in r["matches"]] == [cid(3), cid(17), cid(42)]


def test_content_match_real_rename(tmp_path):
    old = tmp_path / "tmp_edit.tmp.jpg"
    new = tmp_path / "IMG_renamed_edited.jpg"
    old.write_bytes(b"x")
    old.rename(new)
    f = g.CallbackFile(path=str(new), name=new.name, content_hash="h",
                       meta={"content_id": cid(7), "source_content_id": cid(7)},
                       renamed_from=str(old))
    res = g.match_edit_results([cid(7)], [f], {cid(7): "/original/IMG_0007.jpg"})
    assert res["matched_count"] == 1
    assert res["matches"][0]["via"] == "content_id"
    assert res["path_match"]["matched_count"] == 0


# ---------------------------------------------------------------------------
# 5. 排序按用户顺序提交
# ---------------------------------------------------------------------------
def test_user_order_exact_drag_permutation():
    r = g.gal_user_order(1)
    expected = [cid(23), cid(2), cid(7), cid(19), cid(11)]
    assert r["user_order"] == expected
    assert r["submitted_order"] == expected
    assert r["order_preserved"] is True
    assert r["naive"]["submit_order"] == [cid(2), cid(7), cid(11), cid(19), cid(23)]


def test_ordered_selection_move_and_submit():
    s = g.OrderedSelection()
    for x in (cid(1), cid(2), cid(3)):
        s.add(x)
    s.move(0, 2)
    assert s.order == [cid(2), cid(3), cid(1)]
    assert s.submit()["order"] == [cid(2), cid(3), cid(1)]


# ---------------------------------------------------------------------------
# 6. 上限按去重计数
# ---------------------------------------------------------------------------
def test_limit_counts_unique():
    r = g.gal_limit_dedup(1)
    assert r["cap"] == 9
    assert r["raw_entry_count"] == 10
    assert r["raw_unique_count"] == 9
    assert r["naive"]["rejected"] == [cid(9)]
    assert r["unique_count"] == 9
    assert r["duplicate_hits"] == 1
    assert r["tenth_rejected"] is True
    assert r["rejected"]["reason"] == "LIMIT_REACHED"
    assert r["fixed"]["swap_in"]["accepted"] is True
    assert r["fixed"]["order"] == [cid(i) for i in (1, 2, 4, 5, 6, 7, 8, 9, 10)]


def test_dedup_selector_cap_and_duplicate():
    ds = g.DedupSelector(cap=3)
    for i in (1, 2, 3):
        assert ds.add(cid(i))["accepted"]
    assert ds.add(cid(2))["duplicate"] is True
    assert ds.count == 3
    overflow = ds.add(cid(4))
    assert overflow["accepted"] is False
    assert overflow["reason"] == "LIMIT_REACHED"


def test_ordered_selection_raises_at_tenth():
    s = g.OrderedSelection(cap=9)
    for i in range(1, 10):
        s.add(cid(i))
    with pytest.raises(g.SelectionLimitError) as exc:
        s.add(cid(10))
    assert exc.value.rejected == cid(10)


# ---------------------------------------------------------------------------
# 7. 生命周期与流水线
# ---------------------------------------------------------------------------
def test_lifecycle_reports_green():
    assert g.validate_gallery(1)["ok"] is True
    m = g.metrics_gallery(1)
    assert m["all_requirements_met"] is True
    assert m["metrics"]["submission_order_is_user_order"] is True
    a = g.audit_gallery(1)
    assert a["all_stages_ran"] is True and a["seq_monotonic"] is True
    fb = g.fallback_gallery(1)
    assert fb["all_safe"] is True and fb["all_errors_structured"] is True
    assert g.determinism_gallery(1)["deterministic"] is True
    rp = g.replay_gallery(1)
    assert rp["ok"] is True and rp["replay_matches"] is True


def test_chain_load_build_render_validate():
    v = g.validate_gallery(g.render_gallery(g.build_gallery(g.load_gallery(1))))
    assert v["ok"] is True and v["valid"] is True


@pytest.mark.parametrize("seed", [1, 2, 3, 7, 42])
def test_canonical_pipeline_multi_seed(seed):
    w, run = g.run_canonical_pipeline(seed)
    v = g.validate_world(w)
    assert run["ok"] is True
    assert v["ok"] is True
    assert g.determinism_gallery(seed)["deterministic"] is True


def test_replay_unknown_op_structured():
    rp = g.replay_gallery([{"op": "explode"}])
    assert rp["ok"] is False
    assert "unknown op" in rp["steps"][0]["error"]


def test_fallback_unknown_scenario_raises():
    with pytest.raises(g.GalleryConfigError):
        g.fallback_gallery("NO_SUCH_SCENARIO")
