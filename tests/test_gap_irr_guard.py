"""Immediate guard for the broken by_user coding-comparison overload."""

from __future__ import annotations

import pytest

from qualix.db import Project
from qualix.services import coding, queries, sources


def test_by_user_comparison_is_rejected_explicitly(tmp_path):
    p = Project.create(tmp_path / "irr.qlx", "IRR guard")
    try:
        src = sources.add_text(p, "Doc", "alpha beta")
        code = coding.create_code(p, "A")
        coding.code_span(p, code["id"], src["item_id"], 0, 5)
        with pytest.raises(ValueError, match="not supported"):
            queries.coding_comparison(p, code["id"], code["id"], by_user=True)
        # Normal code-vs-code comparison (same code here) still works.
        res = queries.coding_comparison(p, code["id"], code["id"])
        assert res["kappa"] == 1.0
    finally:
        p.close()
