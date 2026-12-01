import pytest
import mobile.gallery as mod

CASES = [
    ("gal_page_seq", (1,)),
    ("gal_decode_window", (1,)),
    ("gal_permission_mode", (1,)),
    ("gal_content_match", (1,)),
    ("gal_user_order", (1,)),
    ("gal_limit_dedup", (1,)),
    ("load_gallery", (1,)),
    ("build_gallery", (1,)),
    ("render_gallery", (1,)),
    ("validate_gallery", (1,)),
    ("metrics_gallery", (1,)),
    ("audit_gallery", (1,)),
    ("fallback_gallery", (1,)),
    ("determinism_gallery", (1,)),
    ("replay_gallery", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
