"""GAP-CASE-05 residual privacy tests: consent cases, purge and PII scan."""

from __future__ import annotations

from qualix.db import ConflictError, Project
from qualix.services import audit, cases, items, privacy, sources


def _case_attr(p, name="Jane Doe"):
    case = cases.create_case(p, name, description=f"{name} notes")
    cls = cases.create_classification(p, "Participants", kind="case")
    attr = cases.create_attribute(p, cls["id"], "Role", data_type="text")
    cases.set_value(p, attr["id"], case["id"], name)
    return case, cls, attr


def test_consent_case_link_api_unlink_and_delete_guard(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path = tmp_path / "consent-cases.qlx"
    p = Project.create(path, "Consent Cases")
    try:
        case, _cls, _attr = _case_attr(p, "Jane Doe")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"])
        linked = privacy.link_cases(p, consent["id"], [case["id"]])
        assert linked["added"] == 1
        assert linked["case_ids"] == [case["id"]]
        assert linked["cases"][0]["case_name"] == "Jane Doe"
        assert privacy.get_consent(p, consent["id"])["case_ids"] == [case["id"]]
        # Shared cases need an explicit opt-in.
        other = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"])
        try:
            privacy.link_cases(p, other["id"], [case["id"]])
            assert False
        except ConflictError:
            pass
        shared = privacy.link_cases(
            p, other["id"], [case["id"]], allow_shared=True)
        assert shared["shared"] is True
        # Linked cases cannot be deleted until unlinked.
        try:
            items.delete(p, case["id"])
            assert False
        except PermissionError:
            pass
        # Undo/redo the consent-case link command round-trips the row.
        privacy.unlink_case(p, other["id"], case["id"])
        assert case["id"] not in privacy.get_consent(p, other["id"])["case_ids"]
        audit.undo_last(p)
        assert case["id"] in privacy.get_consent(p, other["id"])["case_ids"]
        audit.redo_last(p)
        assert case["id"] not in privacy.get_consent(p, other["id"])["case_ids"]
        privacy.unlink_case(p, consent["id"], case["id"])
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        # Re-link through HTTP to verify route validation and JSON shape.
        consent_id = client.get("/api/v1/privacy/consents").json()[
            "consents"][0]["id"]
        case_id = client.get("/api/v1/cases").json()["cases"][0]["item"]["id"]
        r = client.post(f"/api/v1/privacy/consents/{consent_id}/cases",
                        json={"case_ids": [case_id]})
        assert r.status_code == 200, r.text
        assert r.json()["case_ids"] == [case_id]
        r = client.get(f"/api/v1/privacy/consents/{consent_id}/cases")
        assert [c["case_id"] for c in r.json()["cases"]] == [case_id]
        r = client.delete(
            f"/api/v1/privacy/consents/{consent_id}/cases/{case_id}")
        assert r.status_code == 200, r.text
        assert r.json()["case_ids"] == []
        r = client.post(f"/api/v1/privacy/consents/{consent_id}/cases",
                        json={"case_ids": "bad"})
        assert r.status_code == 400
    finally:
        client.close()


def test_withdraw_explicit_consent_case_zero_sources_purges_case(tmp_path):
    p = Project.create(tmp_path / "case-only.qlx", "Case Only")
    try:
        case, _cls, _attr = _case_attr(p, "Jane Doe")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [case["id"]])
        result = privacy.withdraw_consent(p, consent["id"])
        assert result["counts"]["cases"] == 1
        assert result["counts"]["case_attribute_values"] >= 1
        assert items.get(p, case["id"]) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (case["id"],)) == 0
        assert p.scalar(
            "SELECT COUNT(*) FROM consent_cases WHERE case_id = ?",
            (case["id"],)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_withdraw_all_bound_sources_purges_case(tmp_path):
    p = Project.create(tmp_path / "all-bound.qlx", "All Bound")
    try:
        src = sources.add_text(p, "Interview Jane", "private quote")
        case = cases.create_case(p, "Jane Doe")
        cases.link_sources(p, case["id"], [src["item_id"]], link_kind="whole")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"], source_ids=[src["item_id"]])
        result = privacy.withdraw_consent(p, consent["id"])
        assert result["counts"]["cases"] == 1
        assert result["counts"]["case_source_links"] == 1
        assert items.get(p, case["id"]) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM case_source_links WHERE case_id = ?",
            (case["id"],)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_withdraw_mixed_case_scrubs_identity_and_unlinks_purged_source(tmp_path):
    p = Project.create(tmp_path / "mixed.qlx", "Mixed")
    try:
        gone = sources.add_text(p, "Interview Jane", "private quote")
        kept = sources.add_text(p, "Public", "public note")
        case, _cls, attr = _case_attr(p, "Jane Doe")
        p.execute("UPDATE items SET props = ? WHERE id = ?",
                  ('{"alias": "Jane Doe"}', case["id"]))
        p.commit()
        cases.link_sources(
            p, case["id"], [gone["item_id"], kept["item_id"]],
            link_kind="whole")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Doe",
            purposes=["analysis"], source_ids=[gone["item_id"]])
        result = privacy.withdraw_consent(p, consent["id"])
        assert result["counts"]["cases"] == 0
        assert result["counts"]["cases_scrubbed"] == 1
        assert result["counts"]["case_source_links"] == 1
        assert result["counts"]["attribute_values_scrubbed"] >= 1
        row = p.query_one(
            "SELECT name, description, props FROM items WHERE id = ?",
            (case["id"],))
        assert row is not None
        assert "Jane" not in row["name"] and "Doe" not in row["name"]
        assert "Jane" not in row["description"]
        assert "Jane" not in row["props"]
        values = [r["value_text"] for r in p.query(
            "SELECT value_text FROM attribute_values WHERE item_id = ?",
            (case["id"],))]
        assert values and all("Jane" not in (v or "") for v in values)
        remaining = {r["source_id"] for r in p.query(
            "SELECT source_id FROM case_source_links WHERE case_id = ?",
            (case["id"],))}
        assert remaining == {kept["item_id"]}
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_pii_scan_covers_cases_aliases_descriptions_and_attributes(tmp_path):
    p = Project.create(tmp_path / "scan-case.qlx", "Scan Case")
    try:
        case, _cls, attr = _case_attr(p, "Jane Doe")
        p.execute("UPDATE items SET props = ? WHERE id = ?",
                  ('{"alias": "+1 555-123-4567"}', case["id"]))
        p.execute("UPDATE attribute_values SET value_text = ? WHERE item_id = ?",
                  ("jane.doe@example.org", case["id"]))
        p.commit()
        result = privacy.scan_pii(p, scope="all")
        assert result["cases_scanned"] == 1
        assert result["attributes_scanned"] == 1
        by_field = {(f["item_type"], f["field"]): f for f in result["findings"]}
        assert by_field[("case", "name")]["kind"] == "name"
        assert by_field[("case", "description")]["kind"] == "name"
        assert by_field[("case", "alias")]["kind"] == "phone"
        assert by_field[("attribute_value", "Role")]["kind"] == "email"
        # Content scope includes cases and attribute values too.
        content = privacy.scan_pii(p)
        assert content["cases_scanned"] == 1
        assert content["attributes_scanned"] == 1
        assert p.scalar("SELECT COUNT(*) FROM event_log") >= 0
    finally:
        p.close()


def test_withdraw_purges_case_bound_to_withdrawn_memo(tmp_path):
    from qualix.services import memos

    p = Project.create(tmp_path / "memo-bound.qlx", "Memo Bound")
    try:
        src = sources.add_text(p, "Interview", "private quote")
        memo = memos.create(p, "Memo", "unlinked note")
        case = cases.create_case(p, "Participant")
        cases.link_sources(p, case["id"], [memo["item_id"]], link_kind="whole")
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Participant",
            purposes=["analysis"], source_ids=[src["item_id"]])
        # Purge the memo through an unlinked-memo withdrawal path: memo text
        # contains the source name so the memo joins the withdrawal closure.
        p.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                  ("Interview material", memo["item_id"]))
        p.commit()
        from qualix.services import relations
        relations.link_memo(p, memo["item_id"], src["item_id"])
        result = privacy.withdraw_consent(p, consent["id"])
        assert result["counts"]["sources"] == 1
        assert result["counts"]["cases"] == 1
        assert items.get(p, case["id"]) is None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_case_pseudonym_uses_explicit_and_derived_consent_codes(tmp_path):
    p = Project.create(tmp_path / "case-pseudo.qlx", "Case Pseudo")
    try:
        src = sources.add_text(p, "Interview", "text")
        derived_a = cases.create_case(p, "Case Alpha")
        derived_b = cases.create_case(p, "Case Beta")
        cases.link_sources(p, derived_a["id"], [src["item_id"]])
        cases.link_sources(p, derived_b["id"], [src["item_id"]])
        explicit = cases.create_case(p, "Unrelated Name")
        consent = privacy.create_consent(
            p, participant_code="P07", purposes=["analysis"],
            source_ids=[src["item_id"]])
        privacy.link_cases(p, consent["id"], [explicit["id"]])
        by_id, _by_name = privacy.case_pseudonym_map(p)
        assert by_id[derived_a["id"]] == "P07-01"
        assert by_id[derived_b["id"]] == "P07-02"
        assert by_id[explicit["id"]].startswith("P07-")
        assert "Unrelated" not in by_id[explicit["id"]]
    finally:
        p.close()


def test_withdraw_purges_case_legacy_related_to_withdrawn_memo(tmp_path):
    from qualix.services import memos, relations

    p = Project.create(tmp_path / "legacy-memo.qlx", "Legacy Memo")
    try:
        src = sources.add_text(p, "Interview", "private quote")
        memo = memos.create(p, "Memo", "memo content")
        relations.link_memo(p, memo["item_id"], src["item_id"])
        case, _cls, attr = _case_attr(p, "Jane Legacy")
        relations.create_relationship(p, case["id"], memo["item_id"])
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Jane Legacy",
            purposes=["analysis"], source_ids=[src["item_id"]])
        result = privacy.withdraw_consent(p, consent["id"])
        assert result["counts"]["memos"] == 1
        assert result["counts"]["cases"] == 1
        assert items.get(p, case["id"]) is None
        assert p.scalar(
            "SELECT COUNT(*) FROM attribute_values WHERE item_id = ?",
            (case["id"],)) == 0
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_withdraw_parent_case_protects_child_linked_to_other_consent(tmp_path):
    p = Project.create(tmp_path / "child-consent.qlx", "Child Consent")
    try:
        src = sources.add_text(p, "Interview", "private quote")
        parent = cases.create_case(p, "Parent")
        child = cases.create_case(p, "Child", parent_id=parent["id"])
        cases.link_sources(p, child["id"], [src["item_id"]], link_kind="whole")
        primary = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src["item_id"]])
        other = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"])
        privacy.link_cases(p, primary["id"], [parent["id"]])
        privacy.link_cases(p, other["id"], [child["id"]])
        result = privacy.withdraw_consent(p, primary["id"])
        assert result["counts"]["cases"] == 1
        assert result["counts"]["child_cases_moved"] == 1
        assert items.get(p, parent["id"]) is None
        assert items.get(p, child["id"]) is not None
        assert privacy.get_consent(p, other["id"])["case_ids"] == [child["id"]]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_case_pseudonym_tokens_never_collide_with_participant_codes(tmp_path):
    p = Project.create(tmp_path / "collision.qlx", "Collision")
    try:
        src = sources.add_text(p, "Interview", "quota text")
        c1 = cases.create_case(p, "One")
        c2 = cases.create_case(p, "Two")
        c3 = cases.create_case(p, "Three")
        cases.link_sources(p, c1["id"], [src["item_id"]])
        cases.link_sources(p, c2["id"], [src["item_id"]])
        p07 = privacy.create_consent(
            p, participant_code="P07", purposes=["analysis"],
            source_ids=[src["item_id"]])
        p0701 = privacy.create_consent(
            p, participant_code="P07-01", purposes=["analysis"])
        privacy.link_cases(p, p0701["id"], [c3["id"]])
        by_id, _ = privacy.case_pseudonym_map(p)
        tokens = list(by_id.values())
        assert len(tokens) == len(set(tokens)) == 3
        assert all("One" not in t and "Two" not in t and "Three" not in t
                   for t in tokens)
    finally:
        p.close()


def test_withdraw_protected_child_branch_descendants_and_link_counts(tmp_path):
    p = Project.create(tmp_path / "nested-child.qlx", "Nested Child")
    try:
        src = sources.add_text(p, "Interview", "private quote")
        parent = cases.create_case(p, "Parent")
        child = cases.create_case(p, "Child", parent_id=parent["id"])
        grandchild = cases.create_case(p, "Grandchild", parent_id=child["id"])
        cases.link_sources(p, child["id"], [src["item_id"]], link_kind="whole")
        primary = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src["item_id"]])
        other = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"])
        privacy.link_cases(p, primary["id"], [parent["id"]])
        privacy.link_cases(p, other["id"], [child["id"]])
        result = privacy.withdraw_consent(p, primary["id"])
        assert result["counts"]["cases"] == 1
        assert result["counts"]["child_cases_moved"] == 1
        assert result["counts"]["case_source_links"] == 1
        assert items.get(p, parent["id"]) is None
        assert items.get(p, child["id"]) is not None
        assert items.get(p, grandchild["id"]) is not None
        assert p.query_one(
            "SELECT parent_id FROM items WHERE id = ?", (grandchild["id"],)
        )["parent_id"] == child["id"]
        assert privacy.get_consent(p, other["id"])["case_ids"] == [child["id"]]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_withdraw_protected_branch_shields_deep_descendants(tmp_path):
    p = Project.create(tmp_path / "deep-branch.qlx", "Deep Branch")
    try:
        src = sources.add_text(p, "Interview", "private quote")
        parent = cases.create_case(p, "Parent")
        mid = cases.create_case(p, "Mid", parent_id=parent["id"])
        grand = cases.create_case(p, "Grand", parent_id=mid["id"])
        great = cases.create_case(p, "Great", parent_id=grand["id"])
        leaf = cases.create_case(p, "Leaf", parent_id=great["id"])
        cases.link_sources(p, grand["id"], [src["item_id"]])
        primary = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src["item_id"]])
        other = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"])
        privacy.link_cases(p, primary["id"], [parent["id"]])
        privacy.link_cases(p, other["id"], [grand["id"]])
        result = privacy.withdraw_consent(p, primary["id"])
        assert result["counts"]["cases"] == 2
        assert result["counts"]["child_cases_moved"] == 1
        assert result["counts"]["case_source_links"] == 1
        assert items.get(p, parent["id"]) is None
        assert items.get(p, mid["id"]) is None
        assert items.get(p, grand["id"]) is not None
        assert items.get(p, great["id"]) is not None
        assert items.get(p, leaf["id"]) is not None
        assert privacy.get_consent(p, other["id"])["case_ids"] == [grand["id"]]
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_withdraw_nested_protected_cases_both_survive(tmp_path):
    p = Project.create(tmp_path / "nested-protected.qlx", "Nested Protected")
    try:
        src_a = sources.add_text(p, "Interview A", "private a")
        src_b = sources.add_text(p, "Interview B", "private b")
        parent = cases.create_case(p, "Parent")
        child = cases.create_case(p, "Child", parent_id=parent["id"])
        grand = cases.create_case(p, "Grand", parent_id=child["id"])
        leaf = cases.create_case(p, "Leaf", parent_id=grand["id"])
        cases.link_sources(p, child["id"], [src_a["item_id"]])
        cases.link_sources(p, grand["id"], [src_b["item_id"]])
        primary = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src_a["item_id"], src_b["item_id"]])
        other1 = privacy.create_consent(
            p, participant_code="P02", purposes=["analysis"])
        other2 = privacy.create_consent(
            p, participant_code="P03", purposes=["analysis"])
        privacy.link_cases(p, primary["id"], [parent["id"]])
        privacy.link_cases(p, other1["id"], [child["id"]])
        privacy.link_cases(p, other2["id"], [grand["id"]])
        result = privacy.withdraw_consent(p, primary["id"])
        assert result["counts"]["cases"] == 1
        assert result["counts"]["child_cases_moved"] == 1
        assert result["counts"]["case_source_links"] == 2
        assert items.get(p, parent["id"]) is None
        for cid in (child["id"], grand["id"], leaf["id"]):
            assert items.get(p, cid) is not None
        assert privacy.get_consent(p, other1["id"])["case_ids"] == [child["id"]]
        assert privacy.get_consent(p, other2["id"])["case_ids"] == [grand["id"]]
        assert p.self_check()["ok"] is True
    finally:
        p.close()
