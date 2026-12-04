import pytest
import desktop.winresize as mod

CASES = [
    ("wnr_panel_ratio", (1,)),
    ("wnr_min_width", (1,)),
    ("wnr_breakpoint_reflow", (1,)),
    ("wnr_drag_constrain", (1,)),
    ("wnr_restore_rect", (1,)),
    ("wnr_overflow_clip", (1,)),
    ("load_winresize", (1,)),
    ("build_winresize", (1,)),
    ("render_winresize", (1,)),
    ("validate_winresize", (1,)),
    ("metrics_winresize", (1,)),
    ("audit_winresize", (1,)),
    ("fallback_winresize", (1,)),
    ("determinism_winresize", (1,)),
    ("replay_winresize", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
