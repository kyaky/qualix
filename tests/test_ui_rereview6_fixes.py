"""Tests for UI/backend rereview6 findings."""

from __future__ import annotations

import json

from starlette.testclient import TestClient

from qualix.db import Project
from qualix.services import (
    cases,
    coding,
    logbook as logbook_svc,
    privacy,
    sources,
)
from qualix.web.app import create_app


def _client(path):
    return TestClient(create_app(path), raise_server_exceptions=False)


def _bump_privacy(p):
    from qualix.services import privacy_guard
    try:
        c = privacy.create_consent(
            p, participant_code="BUMP", purposes=["analysis"])
        privacy.withdraw_consent(p, c["id"])
        return privacy_guard.privacy_revision(p)
    finally:
        p.close()


def test_consent_withdrawal_api_purges_explicitly_linked_case(tmp_path):
    path = tmp_path / "case-consent.qlx"
    p = Project.create(path, "Case consent")
    try:
        src = sources.add_text(p, "S", "text")
        case = cases.create_case(p, "Pat")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[src["item_id"]])
        privacy.link_cases(p, consent["id"], [case["id"]])
    finally:
        p.close()
    client = _client(path)
    try:
        r = client.post(
            f"/api/v1/privacy/consents/{consent['id']}/withdraw",
            json={"reason": "full", "expected_source_ids": [src["item_id"]],
                  "expected_case_ids": [case["id"]]})
        assert r.status_code == 200, r.text
        p = Project.open(path)
        try:
            assert p.query_one("SELECT id FROM items WHERE id = ?",
                               (case["id"],)) is None
            assert p.query_one(
                "SELECT 1 FROM consent_records WHERE id = ?",
                (consent["id"],)) is None
        finally:
            p.close()
    finally:
        client.close()


def test_stale_code_update_rejected_after_privacy_revision(tmp_path):
    path = tmp_path / "code-stale.qlx"
    p = Project.create(path, "Code stale")
    try:
        code = coding.create_code(p, "P01")
        p.close()
        rev = _bump_privacy(Project.open(path))
        assert rev >= 1
        client = _client(path)
        try:
            r = client.patch(f"/api/v1/codes/{code['id']}", json={
                "name": "Participant Secret", "color_argb": 123,
                "expected_privacy_revision": 0})
            assert r.status_code == 409, r.text
            ok = client.patch(f"/api/v1/codes/{code['id']}", json={
                "color_argb": 123, "expected_privacy_revision": rev})
            assert ok.status_code == 200, ok.text
        finally:
            client.close()
    finally:
        pass


def test_stale_report_save_rejected_after_privacy_revision(tmp_path):
    path = tmp_path / "report-stale.qlx"
    p = Project.create(path, "Report stale")
    _bump_privacy(p)
    client = _client(path)
    try:
        r = client.post("/api/v1/reports", json={
            "name": "Withdrawn Participant",
            "format": "markdown",
            "config": {"blocks": ["summary"], "redaction": "masked"},
            "expected_privacy_revision": 0})
        assert r.status_code == 409, r.text
    finally:
        client.close()


def test_delete_parent_with_nested_items_rejected(tmp_path):
    path = tmp_path / "nested.qlx"
    p = Project.create(path, "Nested")
    try:
        parent = sources.add_text(p, "Parent", "outer")
        child = sources.add_text(p, "Child", "inner",
                                 parent_id=parent["item_id"])
    finally:
        p.close()
    client = _client(path)
    try:
        r = client.delete(f"/api/v1/items/{parent['item_id']}")
        assert r.status_code == 409, r.text
        p = Project.open(path)
        try:
            assert sources.get(p, child["item_id"]) is not None
            assert sources.get(p, parent["item_id"]) is not None
        finally:
            p.close()
    finally:
        client.close()


def test_reference_delete_rejects_stale_code_identity(tmp_path):
    path = tmp_path / "ref-stale.qlx"
    p = Project.create(path, "Ref stale")
    try:
        src = sources.add_text(p, "S", "0123456789")
        a = coding.create_code(p, "A")["id"]
        b = coding.create_code(p, "B")["id"]
        ref = coding.assign_reference(p, a, src["item_id"], 0, 3)
        ref_id = ref["reference"]["id"]
        coding.recode_reference(p, ref_id, b)
    finally:
        p.close()
    client = _client(path)
    try:
        bad = client.delete(
            f"/api/v1/references/{ref_id}",
            params={"expected_code_id": a})
        assert bad.status_code == 409, bad.text
        p = Project.open(path)
        try:
            assert coding.get_reference(p, ref_id) is not None
        finally:
            p.close()
        ok = client.delete(
            f"/api/v1/references/{ref_id}",
            params={"expected_code_id": b})
        assert ok.status_code == 200, ok.text
    finally:
        client.close()


def test_coding_rejects_changed_selected_text_at_same_offsets(tmp_path):
    path = tmp_path / "text-stale.qlx"
    p = Project.create(path, "Text stale")
    try:
        src = sources.add_text(p, "S", "good news today")
        code = coding.create_code(p, "Q")["id"]
        # Another client replaces the source text at the same offsets.
        p.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                  ("grim news today", src["item_id"]))
        p.commit()
    finally:
        p.close()
    client = _client(path)
    try:
        r = client.post("/api/v1/references", json={
            "code_id": code, "source_id": src["item_id"],
            "start_x": 0, "length_x": 4, "selected_text": "good"})
        assert r.status_code == 409, r.text
        batch = client.post("/api/v1/references/batch", json={
            "code_ids": [code], "source_id": src["item_id"],
            "start_x": 0, "length_x": 4, "selected_text": "good"})
        assert batch.status_code == 409, batch.text
        good = client.post("/api/v1/references/batch", json={
            "code_ids": [code], "source_id": src["item_id"],
            "start_x": 0, "length_x": 4, "selected_text": "grim"})
        assert good.status_code == 200, good.text
    finally:
        client.close()


def test_logbook_delete_rejects_stale_revision(tmp_path):
    path = tmp_path / "logbook-stale.qlx"
    p = Project.create(path, "Logbook stale")
    try:
        entry = logbook_svc.create_entry(p, title="First", body="v0")
        updated = logbook_svc.update_entry(
            p, entry["id"], body="v1", expected_revision=entry["revision"])
    finally:
        p.close()
    client = _client(path)
    try:
        bad = client.delete(
            f"/api/v1/logbook/{entry['id']}",
            params={"expected_revision": entry["revision"]})
        assert bad.status_code == 409, bad.text
        p = Project.open(path)
        try:
            assert logbook_svc.get_entry(p, entry["id"]) is not None
        finally:
            p.close()
        ok = client.delete(
            f"/api/v1/logbook/{entry['id']}",
            params={"expected_revision": updated["revision"]})
        assert ok.status_code == 200, ok.text
    finally:
        client.close()


def test_ui_contracts_for_rereview6_draft_and_scope_fixes():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "frontend" / "src"
    privacy = (root / "PrivacyPanel.tsx").read_text(encoding="utf-8")
    withdraw = privacy[privacy.find("const withdrawConsent = ()"):
                       privacy.find("const toggleStatus =")]
    assert "body.source_ids = withdrawTarget.source_ids" not in withdraw
    assert "throw new Error(conflictMessage)" in withdraw
    assert "setWithdrawWarning(" in withdraw
    assert "withdrawWarning && (" in privacy

    codebook = (root / "CodebookPanel.tsx").read_text(encoding="utf-8")
    assert "expected_privacy_revision: privacyRevRef.current" in codebook
    reports = (root / "ReportsPanel.tsx").read_text(encoding="utf-8")
    assert "expected_privacy_revision: generation" in reports

    coding = (root / "CodingPanel.tsx").read_text(encoding="utf-8")
    assert "selected_text: selection.text" in coding
    assert "if (active) void loadWorkspace();" in coding
    assert "apiV1.deleteReference(" in coding
    assert "ref.id, ref.code_id, ref.start_x, ref.length_x" in coding

    app = (root / "App.tsx").read_text(encoding="utf-8")
    assert "selected_text: selection.text" in app
    assert "r.id, r.code_id, r.start_x, r.length_x" in app
    assert "setCodebookPrivacySignal((v) => v + 1);" in app
    assert "annotationTextRef.current.trim() === submittedAnnotation" in app
    assert "if (beforeText !== (detail.source.plain_text || \"\"))" in app

    logbook = (root / "LogbookPanel.tsx").read_text(encoding="utf-8")
    assert "logbookDelete(entry.id, entry.revision)" in logbook
    assert "unchangedSinceSubmit" in logbook

    prompt = (root / "PromptChatPanel.tsx").read_text(encoding="utf-8")
    assert "editorEpochRef.current !== editorEpochAtStart" in prompt
    api = (root / "api.ts").read_text(encoding="utf-8")
    assert "expected_code_id" in api
    assert "expected_revision=" in api
    assert "selected_text?: string" in api


def test_stale_code_creation_rejected_after_privacy_revision(tmp_path):
    path = tmp_path / "create-stale.qlx"
    p = Project.create(path, "Create stale")
    _bump_privacy(p)
    client = _client(path)
    try:
        bad = client.post("/api/v1/items", json={
            "type": "code", "name": "Withdrawn name",
            "expected_privacy_revision": 0})
        assert bad.status_code == 409, bad.text
        bad_update = client.patch("/api/v1/codes/does-not-matter", json={
            "name": "Withdrawn name"})
        # Missing privacy revision is rejected before path validation.
        assert bad_update.status_code == 409, bad_update.text
        p = Project.open(path)
        try:
            from qualix.services import privacy_guard
            rev = privacy_guard.privacy_revision(p)
        finally:
            p.close()
        ok = client.post("/api/v1/items", json={
            "type": "code", "name": "Fresh code",
            "expected_privacy_revision": rev})
        assert ok.status_code == 200, ok.text
    finally:
        client.close()


def test_codebook_creation_sends_privacy_revision_guard():
    from pathlib import Path
    cb = (Path(__file__).resolve().parents[1] / "frontend" / "src"
          / "CodebookPanel.tsx").read_text(encoding="utf-8")
    assert "expected_privacy_revision: startRev," in cb
    assert "apiV1.createCode(name, parent, {" in cb
    api = (Path(__file__).resolve().parents[1] / "frontend" / "src"
           / "api.ts").read_text(encoding="utf-8")
    assert "expected_privacy_revision: body.expected_privacy_revision" in api


def test_stale_memo_create_rejected_after_privacy_revision(tmp_path):
    path = tmp_path / "memo-stale.qlx"
    p = Project.create(path, "Memo stale")
    _bump_privacy(p)
    client = _client(path)
    try:
        bad = client.post("/api/v1/memos", json={
            "name": "Analysis", "text": "Withdrawn participant",
            "expected_privacy_revision": 0})
        assert bad.status_code == 409, bad.text
        p = Project.open(path)
        try:
            from qualix.services import privacy_guard
            rev = privacy_guard.privacy_revision(p)
        finally:
            p.close()
        ok = client.post("/api/v1/memos", json={
            "name": "Analysis", "text": "Fresh",
            "expected_privacy_revision": rev})
        assert ok.status_code == 200, ok.text
    finally:
        client.close()


def test_stale_item_rename_and_annotation_guards(tmp_path):
    path = tmp_path / "rename-annot.qlx"
    p = Project.create(path, "Rename annot")
    try:
        src = sources.add_text(p, "Shared source", "good news today")
        code = coding.create_code(p, "Q")["id"]
    finally:
        p.close()
    p = Project.open(path)
    try:
        _bump_privacy(p)
    finally:
        pass
    client = _client(path)
    try:
        bad = client.patch(f"/api/v1/items/{src['item_id']}",
                           json={"name": "Withdrawn Person"})
        assert bad.status_code == 409, bad.text
        p = Project.open(path)
        try:
            from qualix.services import privacy_guard
            rev = privacy_guard.privacy_revision(p)
        finally:
            p.close()
        # Annotation with stale selected text is rejected even with a fresh
        # privacy revision.
        bad_ann = client.post("/api/v1/annotations", json={
            "item_id": src["item_id"], "text": "note",
            "start_x": 0, "length_x": 4, "selected_text": "gone",
            "expected_privacy_revision": rev})
        assert bad_ann.status_code == 409, bad_ann.text
        bad_ann_rev = client.post("/api/v1/annotations", json={
            "item_id": src["item_id"], "text": "note",
            "start_x": 0, "length_x": 4, "selected_text": "good"})
        assert bad_ann_rev.status_code == 409, bad_ann_rev.text
        ok = client.post("/api/v1/annotations", json={
            "item_id": src["item_id"], "text": "note",
            "start_x": 0, "length_x": 4, "selected_text": "good",
            "expected_privacy_revision": rev})
        assert ok.status_code == 200, ok.text
        # Reference update guards.
        p = Project.open(path)
        try:
            import qualix.services.coding as coding_svc
            a = coding.create_code(p, "A")["id"]
            b = coding.create_code(p, "B")["id"]
            ref = coding_svc.assign_reference(p, a, src["item_id"], 0, 3)
            ref_id = ref["reference"]["id"]
            coding_svc.recode_reference(p, ref_id, b)
        finally:
            p.close()
        stale_recode = client.patch(f"/api/v1/references/{ref_id}", json={
            "code_id": a, "expected_code_id": a})
        assert stale_recode.status_code == 409, stale_recode.text
        stale_resize = client.patch(f"/api/v1/references/{ref_id}", json={
            "start_x": 1, "length_x": 2, "expected_code_id": a})
        assert stale_resize.status_code == 409, stale_resize.text
        # Whole-source coding rejects when the source grew after opening.
        grew = client.post("/api/v1/references/batch", json={
            "code_ids": [b], "source_id": src["item_id"],
            "start_x": 0, "length_x": 4, "selected_text": "good",
            "whole_source": True, "expected_privacy_revision": rev})
        assert grew.status_code == 409, grew.text
        full = client.post("/api/v1/references/batch", json={
            "code_ids": [b], "source_id": src["item_id"],
            "start_x": 0, "length_x": 15,
            "selected_text": "good news today", "whole_source": True,
            "expected_privacy_revision": rev})
        assert full.status_code == 200, full.text
    finally:
        client.close()


def test_ui_contracts_for_rereview9_fixes():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "frontend" / "src"
    app = (root / "App.tsx").read_text(encoding="utf-8")
    assert "expected_privacy_revision: effectivePrivacyRevision" in app
    assert "expected_privacy_revision: effectivePrivacyRevision,\n      });" in app
    cb = (root / "CodebookPanel.tsx").read_text(encoding="utf-8")
    assert "name: value, expected_privacy_revision: privacyRevRef.current" in cb
    coding = (root / "CodingPanel.tsx").read_text(encoding="utf-8")
    assert "whole_source: true" in coding
    assert "expected_code_id: ref.code_id" in coding
    assert "expected_start_x: ref.start_x" in coding
    privacy = (root / "PrivacyPanel.tsx").read_text(encoding="utf-8")
    assert "data-testid=\"withdraw-targets\"" in privacy
    logbook = (root / "LogbookPanel.tsx").read_text(encoding="utf-8")
    assert "editorSessionRef.current !== editorSessionAtStart" in logbook
    prompt = (root / "PromptChatPanel.tsx").read_text(encoding="utf-8")
    assert "const livePrompt = promptDraftRef.current;" in prompt
    assert "editorVersionRef.current = matched.version;" in prompt


def test_stale_write_guards_and_reference_span_validation(tmp_path):
    path = tmp_path / "stale-writes.qlx"
    p = Project.create(path, "Stale writes")
    try:
        src = sources.add_text(p, "Memo source", "hello world")
        memo = sources.add_text(p, "Memo", "original memo")
        cls = cases.create_classification(p, "P")
        c = cases.create_case(p, "Ken")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"])
        privacy.link_cases(p, consent["id"], [c["id"]])
        _bump_privacy(p)
        p = Project.open(path)
        try:
            from qualix.services import privacy_guard
            rev = privacy_guard.privacy_revision(p)
            report = __import__(
                "qualix.services.reports", fromlist=["x"]).save_report(
                p, "Report", "content", format="markdown")
            ann = __import__("qualix.services.annotations",
                             fromlist=["x"]).create(
                p, src["item_id"], "note", start_x=0, length_x=5)
            a = coding.create_code(p, "A")["id"]
            b = coding.create_code(p, "B")["id"]
            ref = coding.assign_reference(p, a, src["item_id"], 0, 5)
            ref_id = ref["reference"]["id"]
        finally:
            p.close()
    finally:
        pass
    client = _client(path)
    try:
        # Create code without privacy revision after withdrawal → 409.
        bad_create = client.post("/api/v1/items", json={
            "type": "code", "name": "Stale code"})
        assert bad_create.status_code == 409, bad_create.text
        bad_source = client.patch(f"/api/v1/sources/{memo['item_id']}", json={
            "text": "stale withdrawn text"})
        assert bad_source.status_code == 409, bad_source.text
        bad_ann = client.patch(f"/api/v1/annotations/{ann['id']}", json={
            "text": "changed"})
        assert bad_ann.status_code == 409, bad_ann.text
        bad_report = client.patch(f"/api/v1/reports/{report['item_id']}", json={
            "name": "Withdrawn name"})
        assert bad_report.status_code == 409, bad_report.text
        # Client B resizes reference to a different passage.
        ok_resize = client.patch(f"/api/v1/references/{ref_id}", json={
            "start_x": 6, "length_x": 5, "expected_code_id": a,
            "expected_start_x": 0, "expected_length_x": 5,
            "selected_text": "hello"})
        assert ok_resize.status_code == 200, ok_resize.text
        # Client A uncodes/re-codes its stale copy → 409.
        stale_del = client.delete(
            f"/api/v1/references/{ref_id}",
            params={"expected_code_id": a, "expected_start_x": 0,
                    "expected_length_x": 5})
        assert stale_del.status_code == 409, stale_del.text
        stale_recode = client.patch(f"/api/v1/references/{ref_id}", json={
            "code_id": b, "expected_code_id": a,
            "expected_start_x": 0, "expected_length_x": 5})
        assert stale_recode.status_code == 409, stale_recode.text
        # Force-replacing the referenced text with equal-length text: a stale
        # Resize using the old selected_text is rejected and review preserved.
        p = Project.open(path)
        try:
            p.execute("UPDATE sources SET plain_text = ? WHERE item_id = ?",
                      ("hello WORLD", src["item_id"]))
            p.execute("UPDATE coding_references SET anchor_state = 'review', "
                      "anchor_note = 'source text edited' WHERE id = ?",
                      (ref_id,))
            p.commit()
        finally:
            p.close()
        stale_resize = client.patch(f"/api/v1/references/{ref_id}", json={
            "start_x": 6, "length_x": 5, "expected_code_id": a,
            "expected_start_x": 6, "expected_length_x": 5,
            "selected_text": "world"})
        assert stale_resize.status_code == 409, stale_resize.text
        p = Project.open(path)
        try:
            row = p.query_one(
                "SELECT anchor_state FROM coding_references WHERE id = ?",
                (ref_id,))
            assert row["anchor_state"] == "review"
        finally:
            p.close()
    finally:
        client.close()
    _ = rev


def test_logbook_adoption_only_invalidates_on_newer_revision():
    from pathlib import Path
    app = (Path(__file__).resolve().parents[1] / "frontend" / "src"
           / "App.tsx").read_text(encoding="utf-8")
    lb = app.find("<LogbookPanel")
    assert lb >= 0
    start = app.find("onPrivacyAdopted={(rev) => {", lb)
    assert start >= 0
    block = app[start:start + 420]
    assert "if (rev > privacyWatermarkRef.current)" in block
    assert "invalidatePrivacyRequests();" in block
    assert block.find("invalidatePrivacyRequests();") > block.find(
        "if (rev > privacyWatermarkRef.current)")


def test_ui_contracts_for_rereview11_fixes():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "frontend" / "src"
    privacy = (root / "PrivacyPanel.tsx").read_text(encoding="utf-8")
    assert "setRetention(null);" in privacy
    assert "}, [loadPrivacy, privacyRevision, knownPrivacyRevision, privacyEpoch]);" in privacy
    assert "if (cleanupWarning) setWithdrawWarning(cleanupWarning);" in privacy
    assert "setWithdrawWarning(cleanupWarning);" in privacy
    prompt = (root / "PromptChatPanel.tsx").read_text(encoding="utf-8")
    assert "editorBaseVersionRef.current ?? selected.version" in prompt
    assert "editorBaseVersionRef.current = saved.version;" in prompt
    app = (root / "App.tsx").read_text(encoding="utf-8")
    assert "memoDraftRef.current.name.trim() === submittedName" in app
    assert "memoDraftRef.current.text === submittedText" in app
