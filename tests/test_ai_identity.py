"""AI-06 AI coder identity, coder filtering, human-vs-AI kappa and statement draft."""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from qualix.constants import AICoder
from qualix.db import ConflictError, Project
from qualix.services import ai as ai_svc
from qualix.services import ai_identity as identity_svc
from qualix.services import audit, coding, exports, privacy, queries, sources
from qualix.web.app import create_app


def _owner(p: Project) -> str:
    return p.scalar("SELECT id FROM users ORDER BY created_at, id LIMIT 1")


def _setup(p: Project) -> dict:
    src = sources.add_text(
        p, "Interview", "I love fishing. The river is calm and the sky is blue.",
        expected_privacy_revision=p.settings().get("privacy_revision", 0))
    codes = {name: coding.create_code(p, name)["id"]
             for name in ("Fishing", "Environment")}
    return {"src": src["item_id"], **codes}


def _save_draft(p: Project, text: str, *, user_id: str | None = None):
    rev = identity_svc.get_statement_draft(p)["revision"]
    return identity_svc.save_statement_draft(
        p, text, user_id=user_id, expected_revision=rev)


def _ai_confirm(p: Project, ids: dict, quote: str, code: str,
                confidence: float = 0.95, *, human: bool = True) -> dict:
    run = ai_svc.run_fake_suggestions(
        p, ids["src"], suggestions=[{
            "code_name": code, "quote": quote, "rationale": "r",
            "confidence": confidence}])
    sid = run["suggestions"][0]["id"]
    res = ai_svc.confirm_suggestion(
        p, sid, user_id=_owner(p), note="confirmed")
    return {"sid": sid, "run": run, "reference": res["reference"]}


def test_ai_coder_profile_visibility_coders_and_annotations(tmp_path):
    p = Project.create(tmp_path / "identity.qlx", "Identity")
    try:
        ids = _setup(p)
        profile = identity_svc.ai_coder_profile(p)
        assert profile["id"] == AICoder.ID
        assert profile["name"] == "AI Agent"
        assert profile["initials"] == "AI"
        assert profile["badge"] == "AI"
        assert profile["visible"] is True
        assert profile["reference_count"] == 0
        # Virtual identity: no users-row side effect.
        assert p.scalar("SELECT COUNT(*) FROM users") == 1

        ref = coding.code_span(
            p, ids["Fishing"], ids["src"], 7, 7,
            created_by=_owner(p))
        ai = _ai_confirm(p, ids, "river", "Environment")["reference"]
        annotated = identity_svc.annotate_references(p, [ref, ai])
        human_row = next(r for r in annotated if r["id"] == ref["id"])
        ai_row = next(r for r in annotated if r["id"] == ai["id"])
        assert human_row["is_ai"] is False
        assert human_row["coder_kind"] == "human"
        assert human_row["coder_name"] == "Default User"
        assert human_row["coder_badge"] is None
        assert ai_row["is_ai"] is True
        assert ai_row["coder_kind"] == "ai"
        assert ai_row["coder_id"] == AICoder.ID
        assert ai_row["coder_name"] == "AI Agent"
        assert ai_row["coder_badge"] == "AI"
        assert ai_row["coder_color_argb"] == AICoder.COLOR_ARGB
        # Human confirmer remains on the AI suggestion/decision, not overwritten.
        assert ai_row["created_by"] == _owner(p)
        assert ai_row["ai_confirmed_by"] == _owner(p)
        assert ai_row["ai_confirmed_by_name"] == "Default User"

        assert [r["id"] for r in identity_svc.filter_references(
            p, [ref, ai], "ai")] == [ai["id"]]
        assert [r["id"] for r in identity_svc.filter_references(
            p, [ref, ai], "human")] == [ref["id"]]
        assert [r["id"] for r in identity_svc.filter_references(
            p, [ref, ai], _owner(p))] == [ref["id"]]
        assert len(identity_svc.filter_references(
            p, [ref, ai], "all")) == 2
        with pytest.raises(ValueError):
            identity_svc.filter_references(p, [ref, ai], "not-a-user")
        with pytest.raises(ValueError):
            identity_svc.filter_references(p, [ref, ai], "x" * 201)

        # Hiding affects default listings but explicit ai filtering still works.
        updated = identity_svc.set_ai_coder_visibility(
            p, False, user_id=_owner(p))
        assert updated["visible"] is False
        assert [r["id"] for r in identity_svc.filter_references(
            p, [ref, ai], None)] == [ref["id"]]
        assert [r["id"] for r in identity_svc.filter_references(
            p, [ref, ai], "ai")] == [ai["id"]]
        assert len(identity_svc.filter_references(
            p, [ref, ai], "all")) == 2
        coders = identity_svc.list_coders(p)
        ai_coder = next(c for c in coders if c["is_ai"])
        human_coder = next(c for c in coders if not c["is_ai"])
        assert ai_coder["visible"] is False
        assert ai_coder["reference_count"] == 1
        assert human_coder["reference_count"] == 1
        assert any(r["event_type"] == "ai.coder.updated"
                   for r in p.query("SELECT event_type FROM event_log"))
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_human_ai_comparison_matches_coding_comparison_formula(tmp_path):
    p = Project.create(tmp_path / "compare.qlx", "Compare")
    try:
        src = sources.add_text(p, "S", "0123456789")
        code = coding.create_code(p, "Code")["id"]
        uid = _owner(p)
        # Human codes 0..4 (5 chars); AI codes 3..7 (5 chars): agree 2 chars.
        coding.code_span(p, code, src["item_id"], 0, 5, created_by=uid)
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "Code", "quote": "34567",
                "rationale": "ai", "confidence": 0.95}])
        ai_svc.confirm_suggestion(p, run["suggestions"][0]["id"], user_id=uid)
        res = queries.human_ai_comparison(p, code_id=code)
        assert res["comparison"] == "human_vs_ai"
        assert res["code_id"] == code
        assert res["ai_coder"]["name"] == "AI Agent"
        assert res["chars_agreed"] == 2
        assert res["chars_only_ai"] == 3
        assert res["chars_only_human"] == 3
        assert res["chars_neither"] == 2
        # agreement = (2+2)/10 = .4; marg .5/.5 => pe .5 => kappa -.2
        assert res["agreement"] == pytest.approx(0.4)
        assert res["kappa"] == pytest.approx(-0.2)
        assert res["ai_references"] == 1
        assert res["human_references"] == 1
        src_row = res["sources"][0]
        assert src_row["spans_ai"] == [{"start": 3, "length": 5, "text": "34567"}]
        assert src_row["spans_human"] == [{"start": 0, "length": 5, "text": "01234"}]
        assert src_row["spans_agreed"] == [
            {"start": 3, "length": 2, "text": "34"}]
        # Aggregate form finds the AI-coded code.
        agg = queries.human_ai_comparison(p)
        assert agg["code_id"] is None
        assert [c["code_id"] for c in agg["by_code"]] == [code]
        assert agg["kappa"] == pytest.approx(-0.2)
        assert agg["agreement"] == pytest.approx(0.4)
        # A code with no AI refs is still returned when explicitly requested,
        # and an empty/no-AI aggregate has a clear undefined reason.
        other = coding.create_code(p, "Other")["id"]
        empty = queries.human_ai_comparison(p, code_id=other)
        assert empty["ai_references"] == 0
        assert empty["kappa"] is None
        assert empty["sources"][0]["spans_ai"] == []
        empty_agg = queries.human_ai_comparison(
            p, source_ids=[sources.add_text(p, "Only", "text")["item_id"]])
        assert empty_agg["by_code"] == []
        assert empty_agg["kappa"] is None
        with pytest.raises(KeyError):
            queries.human_ai_comparison(p, code_id="missing")
        with pytest.raises(ValueError):
            queries.human_ai_comparison(p, source_ids="bad")
    finally:
        p.close()


def test_human_ai_comparison_excludes_incompatible_and_pools_codes(tmp_path):
    p = Project.create(tmp_path / "compare2.qlx", "Compare 2")
    try:
        src = sources.add_text(p, "S", "0123456789")
        c1 = coding.create_code(p, "C1")["id"]
        c2 = coding.create_code(p, "C2")["id"]
        uid = _owner(p)
        coding.code_span(p, c1, src["item_id"], 0, 5, created_by=uid)
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[
                {"code_name": "C1", "quote": "012", "rationale": "r",
                 "confidence": 0.9},
                {"code_name": "C2", "quote": "789", "rationale": "r",
                 "confidence": 0.9},
            ])
        for sug in run["suggestions"]:
            ai_svc.confirm_suggestion(p, sug["id"], user_id=uid)
        # Same-code comparison C1: human 0..5, AI 0..3 => agreed 3, only human 2.
        res = queries.human_ai_comparison(p, code_id=c1)
        assert res["chars_agreed"] == 3
        assert res["chars_only_ai"] == 0
        assert res["chars_only_human"] == 2
        assert res["chars_neither"] == 5
        # Incompatible row (start_y != 0) is excluded and counted.
        coding.code_span(p, c1, src["item_id"], 0, 3, start_y=1,
                         created_by=uid)
        res2 = queries.human_ai_comparison(p, code_id=c1)
        assert res2["excluded_references"] == 1
        assert res2["chars_agreed"] == 3
        # Aggregate pools C1 and C2 as separate (code, source) units.
        agg = queries.human_ai_comparison(p)
        assert [c["code_id"] for c in agg["by_code"]] == [c1, c2]
        assert agg["ai_references"] == 2
        assert agg["human_references"] == 1
        c2_row = next(c for c in agg["by_code"] if c["code_id"] == c2)
        assert c2_row["chars_agreed"] == 0
        assert c2_row["chars_only_ai"] == 3
    finally:
        p.close()


def test_statement_draft_save_validation_export_and_privacy(tmp_path):
    p = Project.create(tmp_path / "statement.qlx", "Statement")
    try:
        ids = _setup(p)
        _ai_confirm(p, ids, "fishing", "Fishing")
        stmt = ai_svc.use_statement(p)
        assert stmt["draft"]["text"] == ""
        assert stmt["narrative"] == ""
        with pytest.raises(ValueError):
            identity_svc.save_statement_draft(p, 123)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            identity_svc.save_statement_draft(p, "x" * 20001)
        with pytest.raises(ValueError):
            _save_draft(p, "text", user_id="missing-user")
        saved = _save_draft(
            p, "AI suggested candidate passages; the researcher confirmed all.",
            user_id=_owner(p))
        assert saved["draft"]["text"].startswith("AI suggested")
        assert saved["draft"]["updated_by"] == _owner(p)
        assert saved["narrative"] == saved["draft"]["text"]
        md = identity_svc.render_use_statement_markdown(p)
        assert "# AI use statement" in md
        assert "## Draft narrative" in md
        assert "researcher confirmed all" in md
        assert "Confirmed by autonomy policy" in md
        # Statement is not leaked in generic project info.
        assert "researcher confirmed all" not in json.dumps(p.info())

        md_export = identity_svc.export_use_statement(p, "md")
        assert b"researcher confirmed all" in md_export.data
        html_export = identity_svc.export_use_statement(p, "html")
        assert b"Draft narrative" in html_export.data
        assert b"researcher confirmed all" in html_export.data
        docx_export = identity_svc.export_use_statement(p, "docx")
        with zipfile.ZipFile(io.BytesIO(docx_export.data)) as zf:
            doc = zf.read("word/document.xml").decode("utf-8")
        assert "Draft narrative" in doc
        assert "researcher confirmed all" in doc
        xlsx_export = identity_svc.export_use_statement(p, "xlsx")
        with zipfile.ZipFile(io.BytesIO(xlsx_export.data)) as zf:
            sheets = [n for n in zf.namelist() if n.startswith("xl/worksheets/")]
            xml = "".join(zf.read(n).decode("utf-8") for n in sheets)
        assert "Draft narrative" in xml
        assert "researcher confirmed all" in xml
        bundle = json.loads(
            identity_svc.export_use_statement(p, "json").data)
        assert bundle["ai_statement"]["draft"]["text"].startswith(
            "AI suggested")
        with pytest.raises(ValueError):
            identity_svc.export_use_statement(p, "csv")

        # Withdrawal scrubs a narrative containing the participant name.
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        _save_draft(
            p, "Alice Smith reviewed the AI suggestions.", user_id=_owner(p))
        privacy.withdraw_consent(p, consent["id"])
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"
        assert "Alice Smith" not in json.dumps(p.settings())
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_exports_extract_coder_identity_and_scoped_statement_omits_draft(tmp_path):
    p = Project.create(tmp_path / "extract-coder.qlx", "Extract coder")
    try:
        ids = _setup(p)
        _ai_confirm(p, ids, "fishing", "Fishing")
        _save_draft(p, "Narrative text", user_id=_owner(p))
        data = json.loads(exports.build_export(p, "json").data)
        ext = data["extracts"][0]
        assert ext["ai_assisted"] is True
        assert ext["coder"] == "AI Agent"
        assert ext["ai_confirmation_source"] == "human"
        assert ext["ai_confirmed_by_name"] == "Default User"
        assert ext["coder_kind"] == "ai"
        assert ext["coder_identity"] == "AI Agent"
        assert ext["coder_badge"] == "AI"
        assert data["ai_statement"]["narrative"] == "Narrative text"
        # Consent-scoped share never includes the global free-text narrative.
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis", "quotation"],
            source_ids=[ids["src"]])
        scoped = json.loads(exports.build_export(
            p, "json", config={"redaction": "consented",
                               "blocks": ["ai_statement"]}).data)
        assert scoped["ai_statement"]["narrative"] == ""
        assert scoped["ai_statement"]["draft"]["text"] == ""
        assert consent
    finally:
        p.close()


def test_ai_identity_api_cli_and_openapi(tmp_path):
    path = tmp_path / "identity-api.qlx"
    p = Project.create(path, "Identity API")
    try:
        ids = _setup(p)
        _ai_confirm(p, ids, "fishing", "Fishing")
        # Add a manual human ref for filtering.
        uid = _owner(p)
        coding.code_span(p, ids["Environment"], ids["src"], 21, 12,
                         created_by=uid)
        p.close()
        client = TestClient(create_app(path))
        r = client.get("/api/coders")
        assert r.status_code == 200
        body = r.json()
        assert body["ai_coder"]["id"] == AICoder.ID
        assert any(c["is_ai"] for c in body["coders"])
        # Default code refs include AI; hide then default excludes, explicit shows.
        r = client.get(f"/api/codes/{ids['Fishing']}")
        assert r.status_code == 200
        assert r.json()["references"][0]["is_ai"] is True
        assert r.json()["references"][0]["coder_badge"] == "AI"
        r = client.patch("/api/ai/coder", json={"visible": False})
        assert r.status_code == 200 and r.json()["visible"] is False
        assert client.get(
            f"/api/codes/{ids['Fishing']}").json()["references"] == []
        assert client.get(
            f"/api/codes/{ids['Fishing']}?coder=ai").json()[
                "references"][0]["is_ai"] is True
        src_refs = client.get(
            f"/api/sources/{ids['src']}").json()["references"]
        assert any(not x["is_ai"] for x in src_refs)
        assert all(not x["is_ai"] for x in src_refs)
        assert client.get(
            f"/api/sources/{ids['src']}?coder=ai&coder=human").status_code == 400
        # Comparison endpoint.
        r = client.post("/api/queries/human-ai-comparison",
                        json={"code_id": ids["Fishing"]})
        assert r.status_code == 200
        assert r.json()["ai_references"] == 1
        assert r.json()["comparison"] == "human_vs_ai"
        assert client.post("/api/queries/human-ai-comparison",
                           json={"bogus": 1}).status_code == 400
        # Statement draft save + validation + export.
        rev = client.get("/api/ai/use-statement").json()["draft"]["revision"]
        r = client.post("/api/ai/use-statement",
                        json={"text": "Researcher reviewed AI suggestions.",
                              "expected_revision": rev,
                              "user_id": uid})
        assert r.status_code == 200
        assert r.json()["narrative"] == "Researcher reviewed AI suggestions."
        rev2 = r.json()["draft"]["revision"]
        assert client.post("/api/ai/use-statement",
                           json={"text": 5,
                                 "expected_revision": rev2}).status_code == 400
        assert client.post("/api/ai/use-statement",
                           json={"text": "x", "bogus": 1,
                                 "expected_revision": rev2}).status_code == 400
        r = client.get("/api/ai/use-statement/export?format=md")
        assert r.status_code == 200
        assert b"Researcher reviewed AI suggestions." in r.content
        assert "no-store" in r.headers.get("cache-control", "")
        assert client.get(
            "/api/ai/use-statement/export?format=exe").status_code == 400
        assert client.get(
            "/api/ai/use-statement/export").status_code == 400
        # OpenAPI documents the new surface.
        openapi = client.get("/api/v1/openapi.json").json()
        paths = openapi["paths"]
        for path_key in ("/api/v1/coders", "/api/v1/ai/coder",
                         "/api/v1/ai/use-statement",
                         "/api/v1/ai/use-statement/export",
                         "/api/v1/queries/human-ai-comparison"):
            assert path_key in paths
        assert "post" in paths["/api/v1/ai/use-statement"]
        assert "patch" in paths["/api/v1/ai/coder"]
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_ai_identity_cli_and_masked_statement_draft(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    path = tmp_path / "identity-cli.qlx"
    p = Project.create(path, "Identity CLI")
    try:
        ids = _setup(p)
        _ai_confirm(p, ids, "fishing", "Fishing")
        uid = _owner(p)
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        p.close()
        runner = CliRunner()
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-coder", "status"])
        assert res.exit_code == 0, res.output
        status = json.loads(res.output)
        assert status["ai_coder"]["name"] == "AI Agent"
        assert any(c["is_ai"] for c in status["coders"])

        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-coder", "compare",
            "--code", ids["Fishing"]])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["ai_references"] == 1

        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-coder", "visibility",
            "--hide", "--user", uid])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["visible"] is False
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-coder", "visibility",
            "--show"])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["visible"] is True

        res = runner.invoke(cli_app, [
            "--project", str(path), "ai-statement", "show", "--format", "md"])
        assert res.exit_code == 0, res.output
        assert "# AI use statement" in res.output
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-statement", "save",
            "--text", "Alice Smith reviewed the AI suggestions."])
        assert res.exit_code == 0, res.output
        assert json.loads(res.output)["narrative"].startswith("Alice Smith")
        draft_file = tmp_path / "draft.txt"
        draft_file.write_text("Narrative from file \u4e2d\u6587", encoding="utf-8")
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-statement", "save",
            "--file", str(draft_file), "--user", uid])
        assert res.exit_code == 0, res.output
        assert "Narrative from file" in json.loads(res.output)["narrative"]
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-statement", "save",
            "--text", "x", "--file", str(draft_file)])
        assert res.exit_code == 1
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-statement", "save"])
        assert res.exit_code == 1
        out = tmp_path / "statement.md"
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-statement", "export",
            "--format", "md", "--out", str(out)])
        assert res.exit_code == 0, res.output
        assert out.exists()
        assert "Narrative from file" in out.read_text(encoding="utf-8")
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-statement", "export",
            "--format", "exe", "--out", str(tmp_path / "bad.bin")])
        assert res.exit_code == 1

        # Masked export masks the free-text narrative; consent scope omits it.
        res = runner.invoke(cli_app, [
            "--project", str(path), "--json", "ai-statement", "save",
            "--text", "Alice Smith reviewed the AI suggestions.",
            "--user", uid])
        assert res.exit_code == 0, res.output
        p = Project.open(path, readonly=True)
        try:
            masked = json.loads(exports.build_export(
                p, "json", config={"redaction": "masked",
                                   "blocks": ["ai_statement"]}).data)
            assert "Alice Smith" not in json.dumps(masked["ai_statement"])
            assert "P01" in masked["ai_statement"]["narrative"]
            assert consent
        finally:
            p.close()
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_withdrawal_no_source_scrubs_saved_reports(tmp_path):
    p = Project.create(tmp_path / "report-purge.qlx", "Report purge")
    try:
        from qualix.services import reports

        identity_svc.save_statement_draft(
            p, "Alice Smith reviewed coding.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        rep = reports.save_report(
            p, "Methods for Alice Smith", "Draft mentions Alice Smith.",
            format="md", config={"blocks": [{"type": "ai_statement",
                                              "title": "Alice Smith appendix"}]})
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent["id"])
        got = reports.get_report(p, rep["item_id"])
        assert "Alice Smith" not in json.dumps(got)
        assert "Alice Smith" not in json.dumps(p.settings())
        assert audit.verify_chain(p)["ok"] is True
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_unicode_nfd_masking_and_withdrawal(tmp_path):
    p = Project.create(tmp_path / "nfd.qlx", "NFD")
    try:
        ids = _setup(p)
        nfc_name = "Jos\u00e9"
        nfd_name = "Jose\u0301"
        nfd_full = "Zoe\u0308 Mu\u0308ller"
        privacy.create_consent(
            p, participant_code="P01", participant_name=nfc_name,
            purposes=["analysis"])
        privacy.create_consent(
            p, participant_code="P02", participant_name="Zo\u00eb M\u00fcller",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, f"{nfd_name} and {nfd_full} reviewed coding.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        narrative = masked["ai_statement"]["narrative"]
        assert nfd_name not in narrative and nfc_name not in narrative
        assert nfd_full not in narrative
        assert "P01" in narrative and "P02" in narrative
        # Withdrawing the NFD-containing draft's own consent literals scrubs it.
        consent = next(
            c for c in privacy.list_consents(p)
            if c["participant_code"] == "P01")
        privacy.withdraw_consent(p, consent["id"])
        draft = identity_svc.get_statement_draft(p)["text"]
        assert nfc_name not in draft and nfd_name not in draft
        assert draft == "[redacted]"
    finally:
        p.close()


def test_stale_draft_revision_cannot_restore_withdrawn_text(tmp_path):
    p = Project.create(tmp_path / "stale-draft.qlx", "Stale draft")
    try:
        ids = _setup(p)
        blank = identity_svc.get_statement_draft(p)["revision"]
        saved = identity_svc.save_statement_draft(
            p, "Alice Smith reviewed coding.", expected_revision=blank)
        old_rev = saved["draft"]["revision"]
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent["id"])
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"
        with pytest.raises(ConflictError):
            identity_svc.save_statement_draft(
                p, "Alice Smith reviewed coding.",
                expected_revision=old_rev)
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"
    finally:
        p.close()


def test_ai_confirmation_provenance_survives_dispute_and_autonomy(tmp_path):
    p = Project.create(tmp_path / "provenance.qlx", "Provenance")
    try:
        ids = _setup(p)
        owner = _owner(p)
        with p.transaction():
            p.execute(
                "INSERT INTO users(id, name, initials, color_argb, created_at) "
                "VALUES ('user-b', 'User B', 'UB', 0, ?)", (audit.utcnow(),))
        confirmed = _ai_confirm(p, ids, "fishing", "Fishing")
        # Dispute/confirm by another user must not rewrite who confirmed it.
        ai_svc.dispute_suggestion(
            confirmed["sid"], user_id="user-b", note="check") if False else None
        ai_svc.dispute_suggestion(
            p, confirmed["sid"], user_id="user-b", note="check")
        refs = identity_svc.annotate_references(
            p, coding.references_for_code(p, ids["Fishing"]))
        assert refs[0]["ai_confirmation_source"] == "human"
        assert refs[0]["ai_confirmed_by"] == owner
        assert refs[0]["ai_confirmed_by_name"] == "Default User"
    finally:
        p.close()

    p = Project.create(tmp_path / "autonomy-prov.qlx", "Autonomy provenance")
    try:
        ids = _setup(p)
        owner = _owner(p)
        run = ai_svc.run_fake_suggestions(
            p, ids["src"], suggestions=[{
                "code_name": "Environment", "quote": "The river is calm",
                "rationale": "r", "confidence": 0.95}])
        from qualix.services import ai_autonomy as auto_svc

        auto_svc.set_autonomy(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.9}, user_id=owner)
        res = auto_svc.evaluate_run(
            p, run_id=run["run"]["id"], user_id=owner)
        assert len(res["auto_confirmed"]) == 1
        refs = identity_svc.annotate_references(
            p, coding.references_for_code(p, ids["Environment"]))
        assert refs[0]["ai_confirmation_source"] == "autonomy"
        assert refs[0]["ai_confirmed_by"] is None
        assert refs[0]["ai_confirmed_by_name"] == ""
    finally:
        p.close()


def test_length_y_and_empty_source_spans_are_incompatible(tmp_path):
    p = Project.create(tmp_path / "coords.qlx", "Coords")
    try:
        src = sources.add_text(p, "S", "I love fishing.")
        code = coding.create_code(p, "Fishing")["id"]
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "Fishing", "quote": "fishing",
                "rationale": "r", "confidence": 0.95}])
        ai_svc.confirm_suggestion(p, run["suggestions"][0]["id"])
        # Same character span, but length_y=2 makes it coordinate-only.
        coding.code_span(p, code, src["item_id"], 7, 7,
                         start_y=0, length_y=2, created_by=_owner(p))
        res = queries.human_ai_comparison(p, code_id=code)
        assert res["excluded_references"] == 1
        assert res["chars_agreed"] == 0
        assert res["chars_only_human"] == 0
        assert res["human_references"] == 0
        assert res["kappa"] != 1.0

        empty = sources.add_text(p, "Empty", "")
        other_code = coding.create_code(p, "Other")["id"]
        coding.code_span(p, other_code, empty["item_id"], 2, 20,
                         created_by=_owner(p))
        empty_res = queries.human_ai_comparison(
            p, code_id=other_code, source_ids=[empty["item_id"]])
        assert empty_res["excluded_references"] == 1
        assert empty_res["chars_only_human"] == 0
        assert empty_res["chars_agreed"] == 0
        assert empty_res["kappa"] is None
    finally:
        p.close()


def test_filtered_coverage_and_api_validation(tmp_path):
    path = tmp_path / "coverage-api.qlx"
    p = Project.create(path, "Coverage API")
    try:
        ids = _setup(p)
        _ai_confirm(p, ids, "fishing", "Fishing")
        uid = _owner(p)
        p.close()
        client = TestClient(create_app(path))
        full = client.get(f"/api/codes/{ids['Fishing']}").json()
        assert full["coverage"]["reference_count"] == 1
        assert full["coverage"]["chars_coded"] == 7
        client.patch("/api/ai/coder", json={"visible": False})
        hidden = client.get(f"/api/codes/{ids['Fishing']}").json()
        assert hidden["references"] == []
        assert hidden["total_references"] == 1
        assert hidden["coverage"]["reference_count"] == 0
        assert hidden["coverage"]["chars_coded"] == 0
        assert hidden["global_coverage"]["chars_coded"] == 7
        explicit = client.get(
            f"/api/codes/{ids['Fishing']}?coder=ai").json()
        assert explicit["coverage"]["chars_coded"] == 7
        src_hidden = client.get(f"/api/sources/{ids['src']}").json()
        assert src_hidden["coverage"]["reference_count"] == 0
        assert src_hidden["global_coverage"]["reference_count"] == 1

        # API strictness aligns with OpenAPI.
        for body in ({"code_id": ""}, {"code_id": None},
                     {"source_ids": None}, {"source_ids": [""]},
                     {"source_ids": [ids["src"], ids["src"]]}):
            assert client.post(
                "/api/queries/human-ai-comparison",
                json=body).status_code == 400
        rev = client.get("/api/ai/use-statement").json()["draft"]["revision"]
        assert client.post("/api/ai/use-statement", json={
            "text": "x", "expected_revision": rev, "user_id": ""}).status_code == 400
        assert client.post("/api/ai/use-statement", json={
            "text": "x"}).status_code == 400
        assert client.post("/api/ai/use-statement", json={
            "text": "x", "expected_revision": "not-the-revision"}).status_code == 409
        assert client.patch("/api/ai/coder", json={
            "visible": True, "user_id": ""}).status_code == 400
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_masked_export_preserves_ai_coder_identity_fields(tmp_path):
    p = Project.create(tmp_path / "mask-ai.qlx", "Mask AI")
    try:
        src = sources.add_text(p, "AI", "I love fishing.")
        code = coding.create_code(p, "Fishing")["id"]
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "Fishing", "quote": "fishing",
                "rationale": "r", "confidence": 0.95}])
        ai_svc.confirm_suggestion(
            p, run["suggestions"][0]["id"], user_id=_owner(p))
        data = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked"}).data)
        ext = data["extracts"][0]
        assert ext["coder_kind"] == "ai"
        assert ext["coder_identity"] == "AI Agent"
        assert ext["coder_badge"] == "AI"
        assert ext["source_name"] != "AI"
    finally:
        p.close()


def test_qdpx_reserved_ai_user_id_is_remapped(tmp_path):
    import zipfile

    from qualix.services import qdpx

    p = Project.create(tmp_path / "qdpx-ai-id.qlx", "QDPX AI id")
    try:
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Project xmlns="urn:QDA-XML:project:1.0" name="AIReserved">'
            f'<Users><User guid="{AICoder.ID}" name="Imported Human" id="h"/></Users>'
            "</Project>")
        qdpx_file = tmp_path / "reserved.qdpx"
        with zipfile.ZipFile(qdpx_file, "w") as zf:
            zf.writestr("project.qde", xml)
        qdpx.import_qdpx(p, qdpx_file)
        imported = p.query_one(
            "SELECT * FROM users WHERE name = 'Imported Human'")
        assert imported is not None
        assert imported["id"] != AICoder.ID
        coders = identity_svc.list_coders(p)
        assert sum(1 for c in coders if c["id"] == AICoder.ID) == 1
        assert sum(1 for c in coders if c["is_ai"]) == 1
        assert any(c["id"] == imported["id"] and not c["is_ai"]
                   for c in coders)
        ids = _setup(p)
        coding.code_span(p, ids["Fishing"], ids["src"], 7, 7,
                         created_by=imported["id"])
        refs = identity_svc.filter_references(
            p, coding.references_for_code(p, ids["Fishing"]),
            imported["id"])
        assert len(refs) == 1 and not refs[0]["is_ai"]
    finally:
        p.close()


def test_cli_io_errors_are_structured_json(tmp_path):
    from typer.testing import CliRunner

    from qualix.cli import app as cli_app

    runner = CliRunner()
    missing = tmp_path / "missing.qlx"
    for args in (
        ["ai-statement", "save", "--text", "test"],
        ["ai-coder", "visibility", "--hide"],
        ["ai-coder", "status"],
        ["ai-statement", "show"],
    ):
        res = runner.invoke(cli_app, ["--project", str(missing), "--json"] + args)
        assert res.exit_code == 1
        payload = json.loads(res.output)
        assert "error" in payload

    path = tmp_path / "cli-io.qlx"
    p = Project.create(path, "CLI IO")
    p.close()
    bad_file = tmp_path / "bad.txt"
    bad_file.write_bytes(b"\xff\xfe\x00bad")
    res = runner.invoke(cli_app, [
        "--project", str(path), "--json", "ai-statement", "save",
        "--file", str(bad_file)])
    assert res.exit_code == 1
    assert "error" in json.loads(res.output)


def test_blank_unsaved_draft_revision_changes_after_any_withdrawal(tmp_path):
    p = Project.create(tmp_path / "blank-rev.qlx", "Blank rev")
    try:
        _setup(p)
        old_rev = identity_svc.get_statement_draft(p)["revision"]
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent["id"])
        new_rev = identity_svc.get_statement_draft(p)["revision"]
        assert new_rev != old_rev
        with pytest.raises(ConflictError):
            identity_svc.save_statement_draft(
                p, "Alice Smith reviewed coding.", expected_revision=old_rev)
        assert identity_svc.get_statement_draft(p)["text"] == ""
    finally:
        p.close()


def test_mixed_unicode_mask_json_shaped_draft_and_html_contact_scrub(tmp_path):
    p = Project.create(tmp_path / "mixed-unicode.qlx", "Mixed unicode")
    try:
        ids = _setup(p)
        privacy.create_consent(
            p, participant_code="P01", participant_name="H\u00e9l\u00e8ne",
            purposes=["analysis"])
        mixed = "He\u0301l\u00e8ne reviewed coding."
        identity_svc.save_statement_draft(
            p, mixed,
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert "He\u0301l\u00e8ne" not in masked["ai_statement"]["narrative"]
        assert "H\u00e9l\u00e8ne" not in masked["ai_statement"]["narrative"]
        assert "P01" in masked["ai_statement"]["narrative"]

        # JSON-shaped plain narrative must match raw literal text.
        privacy.create_consent(
            p, participant_code="P02", participant_name="Alice Smith",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, '{"Alice Smith":"reviewed"}',
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        consent = next(c for c in privacy.list_consents(p)
                       if c["participant_code"] == "P02")
        privacy.withdraw_consent(p, consent["id"])
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"
        assert "Alice Smith" not in json.dumps(p.settings())

        # HTML-escaped contact in a saved report/journal is removed too.
        from qualix.services import reports

        contact = "r&d@example.org"
        privacy.create_consent(
            p, participant_code="P03", contact=contact,
            purposes=["analysis"])
        rep = reports.save_report(
            p, "Contact report",
            "<p>Contact r&amp;d@example.org for details</p>",
            format="html", config={"blocks": ["ai_statement"],
                                   "title": "Contact r&amp;d@example.org"})
        consent = next(c for c in privacy.list_consents(p)
                       if c["participant_code"] == "P03")
        privacy.withdraw_consent(p, consent["id"])
        got = reports.get_report(p, rep["item_id"])
        assert "r&amp;d@example.org" not in json.dumps(got)
        assert "r&d@example.org" not in json.dumps(got)
        for jr in p.query("SELECT forward, inverse FROM command_journal"):
            blob = (jr["forward"] or "") + (jr["inverse"] or "")
            assert "r&amp;d@example.org" not in blob
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_no_source_report_metadata_descendants_and_undo_redo(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "report-undo.qlx", "Report undo")
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        parent = reports.save_report(
            p, "Methods Alice Smith draft", "mentions Alice Smith",
            format="md", config={"blocks": ["ai_statement"],
                                 "title": "Alice Smith"})
        child = reports.save_report(
            p, "Appendix", "neutral", format="md",
            config={"blocks": ["ai_statement"]},
            parent_id=parent["item_id"])
        privacy.withdraw_consent(p, consent["id"])
        listed = reports.list_reports(p)
        blob = json.dumps(listed)
        assert "Alice Smith" not in blob
        child_row = next(r for r in listed if r["item_id"] == child["item_id"])
        assert "Appendix" in child_row["hierarchical_name"]
        got = reports.get_report(p, parent["item_id"])
        assert "Alice Smith" not in json.dumps(got)
        assert json.loads(got["config"])["title"] == "[redacted]"
        for _ in range(4):
            if reports.get_report(p, parent["item_id"]) is None:
                break
            assert audit.undo_last(p)["undone"] is True
        assert reports.get_report(p, parent["item_id"]) is None
        for _ in range(4):
            if len(reports.list_reports(p)) == 2:
                break
            assert audit.redo_last(p)["redone"] is True
        restored = reports.list_reports(p)
        ids = [r["item_id"] for r in restored]
        assert len(ids) == len(set(ids)) == 2
        assert parent["item_id"] in ids and "[redacted]" not in ids
        assert "Alice Smith" not in json.dumps(restored)
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_filtered_coverage_never_exceeds_one_hundred_percent(tmp_path):
    p = Project.create(tmp_path / "coverage-cap.qlx", "Coverage cap")
    try:
        empty = sources.add_text(p, "Empty", "")
        ten = sources.add_text(
            p, "Ten", "0123456789",
            expected_privacy_revision=p.settings().get("privacy_revision", 0))
        code = coding.create_code(p, "C")["id"]
        uid = _owner(p)
        coding.code_span(p, code, empty["item_id"], 2, 20, created_by=uid)
        coding.code_span(p, code, ten["item_id"], 0, 1, created_by=uid)
        coding.code_span(p, code, ten["item_id"], 0, 5, start_y=0,
                         length_y=2, created_by=uid)
        p.close()
        client = TestClient(create_app(tmp_path / "coverage-cap.qlx"))
        body = client.get(f"/api/codes/{code}?coder=human").json()
        assert body["coverage"]["chars_coded"] <= 10
        assert body["coverage"]["coverage"] <= 1.0
        assert body["coverage"]["reference_count"] == 1
        assert body["global_coverage"]["coverage"] <= 1.0
        src = client.get(f"/api/sources/{ten['item_id']}?coder=human").json()
        assert src["coverage"]["coverage"] <= 1.0
        assert src["coverage"]["reference_count"] == 1
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_autonomous_extract_attribution_and_disputed_disclosure(tmp_path):
    from qualix.services import ai_autonomy as auto_svc

    p = Project.create(tmp_path / "auto-export.qlx", "Auto export")
    try:
        ids = _setup(p)
        owner = _owner(p)
        run = ai_svc.run_fake_suggestions(
            p, ids["src"], suggestions=[{
                "code_name": "Fishing", "quote": "fishing",
                "rationale": "r", "confidence": 0.95}])
        auto_svc.set_autonomy(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.9}, user_id=owner)
        res = auto_svc.evaluate_run(p, run_id=run["run"]["id"], user_id=owner)
        assert len(res["auto_confirmed"]) == 1
        data = json.loads(exports.build_export(p, "json").data)
        ext = next(e for e in data["extracts"]
                   if e["ai_assisted"] and e["code_name"] == "Fishing")
        assert ext["coder"] == "AI Agent"
        assert ext["ai_confirmation_source"] == "autonomy"
        assert ext["ai_confirmed_by_name"] == ""
        csv_bytes = exports.build_export(p, "csv").data
        import csv as csv_mod
        rows = list(csv_mod.reader(io.StringIO(csv_bytes.decode("utf-8"))))
        headers = rows[0]
        row = next(dict(zip(headers, r)) for r in rows[1:]
                   if r[1] == "source" and
                   dict(zip(headers, r)).get("AI-Assisted") == "true")
        assert row["Coder"] == "AI Agent"
        assert row["AI Confirmation Source"] == "autonomy"
        # Disputing the confirmed suggestion keeps its reference exported;
        # disclosure must still count it as autonomous (not human-only).
        ai_svc.dispute_suggestion(
            p, run["suggestions"][0]["id"], user_id=owner, note="check")
        stmt = ai_svc.use_statement(p)
        assert stmt["confirmed_by_autonomy"] >= 1
        assert stmt["human_confirmed_only"] is False
        assert exports.build_export(p, "json").data
    finally:
        p.close()


def test_empty_or_unknown_comparison_scopes_rejected(tmp_path):
    p = Project.create(tmp_path / "scope-api.qlx", "Scope API")
    try:
        ids = _setup(p)
        p.close()
        client = TestClient(create_app(tmp_path / "scope-api.qlx"))
        assert client.post("/api/queries/human-ai-comparison",
                           json={"source_ids": []}).status_code == 400
        assert client.post("/api/queries/human-ai-comparison",
                           json={"source_ids": ["missing-source"]}).status_code == 400
        assert client.post("/api/queries/human-ai-comparison",
                           json={"source_ids": [ids["Fishing"]]}).status_code == 400
        assert client.post("/api/queries/human-ai-comparison",
                           json={"source_ids": [ids["src"]]}).status_code == 200
    finally:
        try:
            p.close()
        except Exception:
            pass


def test_withdrawal_preserves_report_exclusions_and_undo_journal_ids(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "exclude-preserve.qlx", "Exclude preserve")
    try:
        private_src = sources.add_text(p, "Private", "secret quotation here")
        public_src = sources.add_text(p, "Public", "public text")
        code = coding.create_code(p, "C")["id"]
        coding.code_span(p, code, private_src["item_id"], 0, 6)
        coding.code_span(p, code, public_src["item_id"], 0, 6)
        rep = reports.save_report(
            p, "Public only", "content", format="json",
            config={"blocks": ["extracts"],
                    "excluded_source_ids": [private_src["item_id"]]})
        # Consent notes carry the excluded source UUID and the word reports.
        consent = privacy.create_consent(
            p, participant_code="P01", notes=private_src["item_id"],
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent["id"])
        got = reports.get_report(p, rep["item_id"])
        cfg = json.loads(got["config"])
        assert cfg["excluded_source_ids"] == [private_src["item_id"]]
        exported = json.loads(exports.build_export(
            p, "json", config=cfg, report_id=rep["item_id"]).data)
        assert all(e["quote"] != "secret" for e in exported["extracts"])
        assert any(e["source_name"] == "Public"
                   for e in exported["extracts"])
        # Undo/redo preserves the report's id and keeps the exclusion.
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        ids = [r["item_id"] for r in reports.list_reports(p)]
        assert ids == [rep["item_id"]]
        assert json.loads(reports.get_report(
            p, rep["item_id"])["config"])["excluded_source_ids"] == [
                private_src["item_id"]]

        # Consent notes equal to table name "reports" cannot corrupt ops.
        consent2 = privacy.create_consent(
            p, participant_code="P02", notes="reports",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent2["id"])
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        assert reports.get_report(p, rep["item_id"]) is not None
    finally:
        p.close()


def test_escaped_unicode_journal_and_descendant_paths_redo(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "escaped-redo.qlx", "Escaped redo")
    try:
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="H\u00e9l\u00e8ne",
            purposes=["analysis"])
        parent = reports.save_report(
            p, "Methods H\u00e9l\u00e8ne", "neutral", format="md",
            config={"blocks": ["ai_statement"], "title": "H\u00e9l\u00e8ne"})
        child = reports.save_report(
            p, "Appendix", "neutral", format="md",
            config={"blocks": ["ai_statement"]},
            parent_id=parent["item_id"])
        privacy.withdraw_consent(p, consent["id"])
        for _ in range(4):
            if reports.get_report(p, parent["item_id"]) is None:
                break
            assert audit.undo_last(p)["undone"] is True
        for _ in range(4):
            if len(reports.list_reports(p)) == 2:
                break
            assert audit.redo_last(p)["redone"] is True
        rows = {r["item_id"]: r for r in reports.list_reports(p)}
        assert len(rows) == 2
        assert "H\u00e9l\u00e8ne" not in json.dumps(rows)
        assert rows[child["item_id"]]["hierarchical_name"].endswith("\\Appendix")
        cfg = json.loads(reports.get_report(
            p, parent["item_id"])["config"])
        assert cfg["title"] == "[redacted]"
        assert "blocks" in cfg
        assert audit.verify_chain(p)["ok"] is True
    finally:
        p.close()


def test_json_shaped_ai_notes_report_names_and_content_scrub(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "json-shaped.qlx", "JSON shaped")
    try:
        src = sources.add_text(
            p, "Keep", "keep text",
            expected_privacy_revision=p.settings().get("privacy_revision", 0))
        code = coding.create_code(p, "C")["id"]
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "C", "quote": "keep", "rationale": "r",
                "confidence": 0.95}])
        sug = run["suggestions"][0]
        json_note = '{"Alice Smith":"reviewed"}'
        with p.transaction():
            p.execute(
                "UPDATE ai_suggestions SET rationale = ?, decision_note = ? "
                "WHERE id = ?", (json_note, json_note, sug["id"]))
        # Unlinked consent withdrawal scrubs both JSON-shaped AI notes.
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent["id"])
        got = ai_svc.get_suggestion(p, sug["id"])
        assert "Alice Smith" not in json.dumps(got)

        # Linked-source withdrawal scrubs a JSON-shaped report name and
        # JSON-shaped report content/content keys through undo/redo.
        src2 = sources.add_text(
            p, "Linked", "linked text",
            expected_privacy_revision=p.settings().get("privacy_revision", 0))
        consent2 = privacy.create_consent(
            p, participant_code="P02", participant_name="Alice Smith",
            purposes=["analysis"], source_ids=[src2["item_id"]])
        rep = reports.save_report(
            p, '{"Alice Smith":"reviewed"}',
            '{"Alice Smith":"Alice Smith"}', format="json",
            config={"blocks": ["ai_statement"]})
        privacy.withdraw_consent(p, consent2["id"])
        listed = reports.list_reports(p)
        assert "Alice Smith" not in json.dumps(listed)
        rep_row = reports.get_report(p, rep["item_id"])
        if rep_row is not None:
            assert "Alice Smith" not in json.dumps(rep_row)
        # Neutral report with config.blocks survives participant "Alex Block".
        consent3 = privacy.create_consent(
            p, participant_code="P03", participant_name="Alex Block",
            purposes=["analysis"])
        neutral = reports.save_report(
            p, "Neutral", "neutral", format="md",
            config={"blocks": ["ai_statement"]})
        privacy.withdraw_consent(p, consent3["id"])
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        nrow = reports.get_report(p, neutral["item_id"])
        if nrow is not None:
            assert "ai_statement" in json.loads(nrow["config"])["blocks"]
    finally:
        p.close()


def test_html_escaped_contact_report_paths_and_json_object_keys_redo(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "html-path.qlx", "HTML path")
    try:
        contact = "r&d@example.org"
        consent = privacy.create_consent(
            p, participant_code="P01", contact=contact,
            purposes=["analysis"])
        parent = reports.save_report(
            p, "Methods r&amp;d@example.org", "neutral", format="md",
            config={"blocks": ["ai_statement"]})
        child = reports.save_report(
            p, "Appendix", "neutral", format="md",
            config={"blocks": ["ai_statement"]}, parent_id=parent["item_id"])
        privacy.withdraw_consent(p, consent["id"])
        rows = {r["item_id"]: r for r in reports.list_reports(p)}
        assert "r&amp;d@example.org" not in json.dumps(rows)
        assert rows[child["item_id"]]["hierarchical_name"].endswith("\\Appendix")

        # JSON object key containing the participant name is scrubbed on redo.
        consent2 = privacy.create_consent(
            p, participant_code="P02", participant_name="Alice Smith",
            purposes=["analysis"])
        rep = reports.save_report(
            p, "Json content", '{"Alice Smith":"Alice Smith"}',
            format="json", config={"blocks": ["ai_statement"]})
        privacy.withdraw_consent(p, consent2["id"])
        for _ in range(4):
            if reports.get_report(p, rep["item_id"]) is None:
                break
            audit.undo_last(p)
        for _ in range(4):
            if reports.get_report(p, rep["item_id"]) is not None:
                break
            audit.redo_last(p)
        restored = reports.get_report(p, rep["item_id"])
        assert restored is None or "Alice Smith" not in json.dumps(restored)
    finally:
        p.close()


def test_partial_unicode_masking_start_z_coverage_and_active_markdown(tmp_path):
    from qualix.services import ai_autonomy as auto_svc

    p = Project.create(tmp_path / "partial-unicode.qlx", "Partial unicode")
    try:
        ids = _setup(p)
        privacy.create_consent(
            p, participant_code="P01", participant_name="Nguy\u1ec5n",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, "Nguy\u00ea\u0303n reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert "Nguy" not in masked["ai_statement"]["narrative"] or \
            "P01" in masked["ai_statement"]["narrative"]
        assert masked["ai_statement"]["narrative"] == "P01 reviewed."

        # start_z coordinate-only reference does not contribute coverage.
        ten = sources.add_text(p, "Ten", "0123456789")
        code = coding.create_code(p, "Coord")["id"]
        coding.code_span(p, code, ten["item_id"], 0, 10, start_z=1,
                         created_by=_owner(p))
        p.close()
        client = TestClient(create_app(tmp_path / "partial-unicode.qlx"))
        cov = client.get(f"/api/codes/{code}?coder=human").json()
        assert cov["coverage"]["chars_coded"] == 0
        assert cov["coverage"]["coverage"] == 0.0
        assert cov["global_coverage"]["chars_coded"] == 0
    finally:
        try:
            p.close()
        except Exception:
            pass

    p = Project.create(tmp_path / "active-md.qlx", "Active markdown")
    try:
        ids = _setup(p)
        owner = _owner(p)
        run = ai_svc.run_fake_suggestions(
            p, ids["src"], suggestions=[{
                "code_name": "Fishing", "quote": "fishing",
                "rationale": "r", "confidence": 0.95}])
        auto_svc.set_autonomy(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.9}, user_id=owner)
        auto_svc.evaluate_run(p, run_id=run["run"]["id"], user_id=owner)
        ai_svc.dispute_suggestion(
            p, run["suggestions"][0]["id"], user_id=owner, note="check")
        stmt = ai_svc.use_statement(p)
        assert stmt["active_confirmed_references"] == 1
        md = identity_svc.render_use_statement_markdown(p)
        assert "Confirmed coding references: 1" in md
        assert "Confirmed by autonomy policy: 1" in md
    finally:
        p.close()


def test_unrelated_notes_do_not_destroy_source_text_on_undo_redo(tmp_path):
    p = Project.create(tmp_path / "source-preserve.qlx", "Source preserve")
    try:
        original = "I enjoy working with others in this team."
        src = sources.add_text(p, "Unrelated", original)
        sources.update_text(p, src["item_id"], original + " Thanks.")
        consent = privacy.create_consent(
            p, participant_code="P01", notes="Review with team",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.get_text(p, src["item_id"]) == original + " Thanks."
        assert audit.undo_last(p)["undone"] is True
        assert sources.get_text(p, src["item_id"]) == original
        assert audit.redo_last(p)["redone"] is True
        assert sources.get_text(p, src["item_id"]) == original + " Thanks."
    finally:
        p.close()


def test_protected_journal_keys_and_json_notes_scrub_on_redo(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "journal-keys.qlx", "Journal keys")
    try:
        # JSON content with keys reason/id matching the withdrawn participant.
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="Alice Smith",
            purposes=["analysis"])
        rep = reports.save_report(
            p, "JSON report", '{"reason":"Alice Smith","id":"Alice Smith"}',
            format="json", config={"blocks": ["ai_statement"]})
        # AI decision note in the same JSON shape.
        src = sources.add_text(p, "Keep", "keep text", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        coding.create_code(p, "C")
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "C", "quote": "keep", "rationale": "r",
                "confidence": 0.95}])
        note = '{"reason":"Alice Smith","id":"Alice Smith"}'
        ai_svc.reject_suggestion(
            p, run["suggestions"][0]["id"], note=note)
        privacy.withdraw_consent(p, consent["id"])
        events = "\n".join(
            r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        assert "Alice Smith" not in events
        assert "Alice Smith" not in json.dumps(
            ai_svc.get_suggestion(p, run["suggestions"][0]["id"]))
        for _ in range(4):
            if reports.get_report(p, rep["item_id"]) is None:
                break
            audit.undo_last(p)
        for _ in range(4):
            if reports.get_report(p, rep["item_id"]) is not None:
                break
            audit.redo_last(p)
        restored = reports.get_report(p, rep["item_id"])
        if restored is not None:
            assert "Alice Smith" not in json.dumps(restored)
        assert "Alice Smith" not in "\n".join(
            r["detail"] or "" for r in p.query(
                "SELECT detail FROM event_log"))
    finally:
        p.close()


def test_escaped_json_values_and_titles_mask_and_scrub(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "escaped-json.qlx", "Escaped json")
    try:
        src = sources.add_text(p, "Keep", "keep text", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        code = coding.create_code(p, "C")["id"]
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "C", "quote": "keep", "rationale": "r",
                "confidence": 0.95}])
        sug = run["suggestions"][0]
        encoded = json.dumps({"reviewer": "H\u00e9l\u00e8ne"})
        privacy.create_consent(
            p, participant_code="P01", participant_name="H\u00e9l\u00e8ne",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, encoded,
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        with p.transaction():
            p.execute(
                "UPDATE ai_suggestions SET rationale = ?, decision_note = ? "
                "WHERE id = ?", (encoded, encoded, sug["id"]))
        masked = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert "H\u00e9l\u00e8ne" not in masked["ai_statement"]["narrative"]
        assert "H\\u00e9l\\u00e8ne" not in masked["ai_statement"]["narrative"]
        rep = reports.save_report(
            p, "Escaped", encoded, format="json",
            config={"blocks": [{"type": "ai_statement",
                                "title": encoded}],
                    "title": encoded})
        consent = next(c for c in privacy.list_consents(p)
                       if c["participant_code"] == "P01")
        privacy.withdraw_consent(p, consent["id"])
        # Draft, report content, suggestion notes all scrubbed after withdrawal.
        draft = identity_svc.get_statement_draft(p)["text"]
        assert "H\u00e9l\u00e8ne" not in draft
        assert "H\\u00e9l\\u00e8ne" not in draft
        got = reports.get_report(p, rep["item_id"])
        if got is not None:
            assert "H\u00e9l\u00e8ne" not in json.dumps(got)
        sug2 = ai_svc.get_suggestion(p, sug["id"])
        assert "H\u00e9l\u00e8ne" not in json.dumps(sug2)
        # JSON-shaped configuration titles scrub keys too (no Alice left).
        consent2 = privacy.create_consent(
            p, participant_code="P02", participant_name="Alice Smith",
            purposes=["analysis"])
        title_json = '{"Alice Smith":"reviewed"}'
        rep2 = reports.save_report(
            p, title_json, "neutral", format="md",
            config={"blocks": [{"type": "ai_statement", "title": title_json}],
                    "title": title_json})
        privacy.withdraw_consent(p, consent2["id"])
        md_export = exports.build_export(
            p, "md", report_id=rep2["item_id"]).data.decode("utf-8")
        assert "Alice Smith" not in md_export
    finally:
        p.close()


def test_canonical_unicode_numeric_entities_single_char_and_journal_metadata(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "canonical-misc.qlx", "Canonical misc")
    try:
        ids = _setup(p)
        privacy.create_consent(
            p, participant_code="P01", participant_name="Vi\u1ec7t",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, "Vi\u00ea\u0323t reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert masked["ai_statement"]["narrative"] == "P01 reviewed."

        # Numeric HTML entity in report path scrubbed preserving Appendix.
        consent_entity = privacy.create_consent(
            p, participant_code="P02", participant_name="O'Connor",
            purposes=["analysis"])
        parent = reports.save_report(
            p, "Methods O&#39;Connor", "neutral", format="md",
            config={"blocks": ["ai_statement"]})
        child = reports.save_report(
            p, "Appendix", "neutral", format="md",
            config={"blocks": ["ai_statement"]}, parent_id=parent["item_id"])
        privacy.withdraw_consent(p, consent_entity["id"])
        rows = {r["item_id"]: r for r in reports.list_reports(p)}
        assert "O&#39;Connor" not in json.dumps(rows)
        assert "O'Connor" not in json.dumps(rows)
        assert rows[child["item_id"]]["hierarchical_name"].endswith("\\Appendix")

        # Single-character non-ASCII participant name masks and scrubs.
        consent_char = privacy.create_consent(
            p, participant_code="P03", participant_name="\u738b",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, "\u738b reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked2 = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert masked2["ai_statement"]["narrative"] == "P03 reviewed."
        privacy.withdraw_consent(p, consent_char["id"])
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"

        # Journal scrubbing keeps AI reference metadata/ids through undo/redo.
        confirmed = _ai_confirm(p, ids, "fishing", "Fishing")
        ref_id = confirmed["reference"]["id"]
        consent_notes = privacy.create_consent(
            p, participant_code="P04", notes="Review coding with team",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent_notes["id"])
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        ref = p.query_one("SELECT * FROM coding_references WHERE id = ?",
                          (ref_id,))
        assert ref is not None and ref["ref_type"] == "coding"
        cmp = queries.human_ai_comparison(p, code_id=ids["Fishing"])
        assert cmp["ai_references"] == 1
        consent_id_notes = privacy.create_consent(
            p, participant_code="P05", notes=ref_id, purposes=["analysis"])
        privacy.withdraw_consent(p, consent_id_notes["id"])
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        assert p.query_one("SELECT 1 FROM coding_references WHERE id = ?",
                           (ref_id,)) is not None
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_block_selectors_preserved_coordinate_counts_and_export_disclosure(tmp_path):
    from qualix.services import ai_autonomy as auto_svc

    p = Project.create(tmp_path / "blocks-coord.qlx", "Blocks coord")
    try:
        ids = _setup(p)
        consent = privacy.create_consent(
            p, participant_code="P01", notes="Share extracts with reviewer",
            purposes=["analysis"])
        rep = reports_save_helper(p, "Neutral report")
        privacy.withdraw_consent(p, consent["id"])
        cfg = json.loads(reports_get_helper(p, rep)["config"])
        assert cfg["blocks"] == ["extracts", "ai_statement"]
        assert exports.build_export(p, "md", report_id=rep).data

        ten = sources.add_text(
    p, "Ten", "0123456789",
    expected_privacy_revision=p.settings().get("privacy_revision", 0))
        code = coding.create_code(p, "Coord")["id"]
        coding.code_span(p, code, ten["item_id"], 0, 10, start_z=1,
                         created_by=_owner(p))
        assert coding.coverage_for_code(p, code)["chars_coded"] == 0
        assert coding.coverage_for_source(p, ten["item_id"])["chars_coded"] == 0
        summary = {c["code_id"]: c for c in coding.code_summary(p)}
        assert summary[code]["coded_chars"] == 0
        bundle = json.loads(exports.build_export(p, "json").data)
        cb = next(c for c in bundle["codebook"] if c["id"] == code)
        assert cb["coded_chars"] == 0

        # Markdown export includes active AI coding total after dispute.
        owner = _owner(p)
        run = ai_svc.run_fake_suggestions(
            p, ids["src"], suggestions=[{
                "code_name": "Fishing", "quote": "fishing",
                "rationale": "r", "confidence": 0.95}])
        auto_svc.set_autonomy(
            p, mode="cruise", confirm="ENABLE CRUISE",
            policy={"min_confidence": 0.9}, user_id=owner)
        auto_svc.evaluate_run(p, run_id=run["run"]["id"], user_id=owner)
        ai_svc.dispute_suggestion(
            p, run["suggestions"][0]["id"], user_id=owner, note="check")
        md = exports.build_export(
            p, "md", config={"blocks": ["ai_statement"]}).data.decode("utf-8")
        assert "Active AI coding references" in md
        assert "Confirmed by autonomy policy" in md
        assert "| Active AI coding references | 1 |" in md
    finally:
        p.close()


def reports_save_helper(p: Project, name: str) -> str:
    from qualix.services import reports

    return reports.save_report(
        p, name, "neutral", format="md",
        config={"blocks": ["extracts", "ai_statement"]})["item_id"]


def reports_get_helper(p: Project, report_id: str) -> dict:
    from qualix.services import reports

    return reports.get_report(p, report_id)


def test_source_name_stopword_tokens_preserve_unrelated_transcript(tmp_path):
    p = Project.create(tmp_path / "stopword-source.qlx", "Stopword source")
    try:
        original = "We work with others."
        keep = sources.add_text(p, "Keep", original)
        sources.update_text(p, keep["item_id"], original + " Extra.")
        target = sources.add_text(p, "Interview with Alex", "target text")
        consent = privacy.create_consent(
            p, participant_code="P01", purposes=["analysis"],
            source_ids=[target["item_id"]])
        privacy.withdraw_consent(p, consent["id"])
        assert sources.get_text(p, keep["item_id"]) == original + " Extra."
        assert audit.undo_last(p)["undone"] is True
        assert sources.get_text(p, keep["item_id"]) == original
        assert audit.redo_last(p)["redone"] is True
        assert sources.get_text(p, keep["item_id"]) == original + " Extra."
    finally:
        p.close()


def test_escaped_json_keys_ai_records_and_nested_config_bypass(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "escaped-keys.qlx", "Escaped keys")
    try:
        src = sources.add_text(p, "Keep", "keep text", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        coding.create_code(p, "C")
        encoded_note = json.dumps({"by": "H\u00e9l\u00e8ne"})
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "C", "quote": "keep",
                "rationale": encoded_note, "confidence": 0.95}])
        sug = run["suggestions"][0]
        ai_svc.reject_suggestion(p, sug["id"], note=encoded_note)
        consent = privacy.create_consent(
            p, participant_code="P01", participant_name="H\u00e9l\u00e8ne",
            purposes=["analysis"])
        draft_json = json.dumps({"H\u00e9l\u00e8ne": "reviewed"})
        identity_svc.save_statement_draft(
            p, draft_json,
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        rep = reports.save_report(
            p, "EscapedKey", draft_json, format="json",
            config={"blocks": ["ai_statement"]})
        privacy.withdraw_consent(p, consent["id"])
        assert "H\u00e9l\u00e8ne" not in identity_svc.get_statement_draft(p)["text"]
        assert "H\\u00e9l\\u00e8ne" not in identity_svc.get_statement_draft(p)["text"]
        got = reports.get_report(p, rep["item_id"])
        if got is not None:
            assert "H\u00e9l\u00e8ne" not in json.dumps(got)
        assert "H\u00e9l\u00e8ne" not in " ".join(
            r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        run_out = p.query_one("SELECT output FROM ai_runs WHERE id = ?",
                              (run["run"]["id"],))["output"]
        assert "H\u00e9l\u00e8ne" not in run_out
        assert "H\\u00e9l\\u00e8ne" not in run_out

        # Nested config JSON inside content/title/note cannot bypass scrub.
        consent2 = privacy.create_consent(
            p, participant_code="P02", participant_name="Alice Smith",
            purposes=["analysis"])
        nested = json.dumps({"config": json.dumps({"type": "Alice Smith"})})
        rep2 = reports.save_report(
            p, "Nested config report", nested, format="json",
            config={"blocks": [{"type": "ai_statement", "title": nested}],
                    "title": nested})
        run2 = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "C", "quote": "keep", "rationale": "r",
                "confidence": 0.95}])
        ai_svc.reject_suggestion(
            p, run2["suggestions"][0]["id"], note=nested)
        privacy.withdraw_consent(p, consent2["id"])
        got2 = reports.get_report(p, rep2["item_id"])
        if got2 is not None:
            assert "Alice Smith" not in json.dumps(got2)
        assert "Alice Smith" not in " ".join(
            r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        for _ in range(4):
            if reports.get_report(p, rep2["item_id"]) is None:
                break
            audit.undo_last(p)
        for _ in range(4):
            if reports.get_report(p, rep2["item_id"]) is not None:
                break
            audit.redo_last(p)
        restored = reports.get_report(p, rep2["item_id"])
        if restored is not None:
            assert "Alice Smith" not in json.dumps(restored)
    finally:
        p.close()


def test_entity_mask_path_single_char_and_confirmer_id_protection(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "entity-identity.qlx", "Entity identity")
    try:
        # Masked Markdown with HTML-entity-encoded name.
        privacy.create_consent(
            p, participant_code="P01", participant_name="O'Connor",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, "O&#39;Connor reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        # Masked exports replace the HTML-entity form too.
        masked_md = exports.build_export(
            p, "md", config={"redaction": "masked",
                             "blocks": ["ai_statement"]}).data.decode("utf-8")
        assert "O&#39;Connor" not in masked_md
        assert "O'Connor" not in masked_md
        masked = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert "O'Connor" not in json.dumps(masked["ai_statement"])
        # Named entity in report path scrubbed preserving Appendix.
        parent = reports.save_report(
            p, "Methods O&apos;Connor", "neutral", format="md",
            config={"blocks": ["ai_statement"]})
        child = reports.save_report(
            p, "Appendix", "neutral", format="md",
            config={"blocks": ["ai_statement"]}, parent_id=parent["item_id"])
        consent = next(c for c in privacy.list_consents(p)
                       if c["participant_code"] == "P01")
        privacy.withdraw_consent(p, consent["id"])
        rows = {r["item_id"]: r for r in reports.list_reports(p)}
        assert "O&apos;Connor" not in json.dumps(rows)
        assert rows[child["item_id"]]["hierarchical_name"].endswith("\\Appendix")

        # Escaped decomposed JSON name masks.
        privacy.create_consent(
            p, participant_code="P02", participant_name="H\u00e9l\u00e8ne",
            purposes=["analysis"])
        draft = json.dumps({"reviewer": "He\u0301le\u0300ne"})
        identity_svc.save_statement_draft(
            p, draft,
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked2 = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert "H\u00e9l\u00e8ne" not in json.dumps(masked2["ai_statement"])
        assert "H\\u00e9l\\u00e8ne" not in json.dumps(masked2["ai_statement"])

        # Single-character non-ASCII name beside ASCII text masks and scrubs.
        privacy.create_consent(
            p, participant_code="P03", participant_name="\u738b",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, "Dr\u738b reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked3 = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert masked3["ai_statement"]["narrative"] == "DrP03 reviewed."
        consent3 = next(c for c in privacy.list_consents(p)
                        if c["participant_code"] == "P03")
        privacy.withdraw_consent(p, consent3["id"])
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"

        # Confirmation decided_by survives a literal matching its UUID digits.
        ids = _setup(p)
        confirmed = _ai_confirm(p, ids, "fishing", "Fishing")
        owner = _owner(p)
        consent4 = privacy.create_consent(
            p, participant_code="P04", notes="0000",
            purposes=["analysis"])
        privacy.withdraw_consent(p, consent4["id"])
        assert audit.undo_last(p)["undone"] is True
        assert audit.redo_last(p)["redone"] is True
        ref = p.query_one("SELECT * FROM coding_references WHERE id = ?",
                          (confirmed["reference"]["id"],))
        assert ref is not None and ref["ai_suggestion_id"]
        sug = ai_svc.get_suggestion(p, confirmed["sid"])
        assert sug["decided_by"] == owner
        assert p.self_check()["ok"] is True
    finally:
        p.close()


def test_legacy_coverage_bounds_and_qdpx_coordinate_roundtrip(tmp_path):
    from qualix.services import qdpx

    p = Project.create(tmp_path / "bounds-qdpx.qlx", "Bounds QDPX")
    try:
        empty = sources.add_text(p, "Empty", "")
        ten = sources.add_text(p, "Ten", "0123456789")
        code = coding.create_code(p, "C")["id"]
        uid = _owner(p)
        coding.code_span(p, code, empty["item_id"], 2, 20, created_by=uid)
        coding.code_span(p, code, ten["item_id"], 0, 1, created_by=uid)
        assert coding.coverage_for_code(p, code)["coverage"] <= 1.0
        assert coding.coverage_for_source(p, empty["item_id"])["chars_coded"] == 0
        summary = next(c for c in coding.code_summary(p) if c["code_id"] == code)
        assert summary["coded_chars"] == 1
        bundle = json.loads(exports.build_export(p, "json").data)
        cb = next(c for c in bundle["codebook"] if c["id"] == code)
        assert cb["coded_chars"] == 1

        # Coordinate-only reference survives QDPX round-trip as extension data
        # rather than being downgraded to a text selection.
        coord_src = sources.add_text(p, "Ten2", "0123456789", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        coord_ref = coding.code_span(
            p, code, coord_src["item_id"], 0, 4, start_y=0, length_y=2,
            created_by=uid)
        out = tmp_path / "coord.qdpx"
        qdpx.export_qdpx(p, out)
        dst = Project.create(tmp_path / "coord-dst.qlx", "Coord dst")
        try:
            qdpx.import_qdpx(dst, out)
            row = dst.query_one(
                "SELECT * FROM coding_references WHERE id = ?",
                (coord_ref["id"],))
            assert row is not None
            assert row["start_y"] == 0 and row["length_y"] == 2
            cov = coding.coverage_for_code(dst, next(
                c["id"] for c in dst.query(
                    "SELECT id FROM items WHERE type = 'code' AND name = 'C'")))
            assert cov["chars_coded"] == 1  # only the valid text reference
        finally:
            dst.close()
    finally:
        p.close()


def test_nested_json_strings_entities_participant_stopwords_and_deleted_ids(tmp_path):
    from qualix.services import reports

    p = Project.create(tmp_path / "round6.qlx", "Round6")
    try:
        # Participant name token that is also a stop word ("An") is protected.
        privacy.create_consent(
            p, participant_code="P01", participant_name="An Nguyen",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, "An reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert masked["ai_statement"]["narrative"] == "P01 reviewed."
        consent = next(c for c in privacy.list_consents(p)
                       if c["participant_code"] == "P01")
        privacy.withdraw_consent(p, consent["id"])
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"

        # Nested JSON string values and escaped keys across every surface.
        src = sources.add_text(p, "Keep", "keep text", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        coding.create_code(p, "C")
        encoded = json.dumps({"by": json.dumps("H\u00e9l\u00e8ne")})
        encoded_key = json.dumps({"H\u00e9l\u00e8ne": "reviewed"})
        run = ai_svc.run_fake_suggestions(
            p, src["item_id"], suggestions=[{
                "code_name": "C", "quote": "keep", "rationale": encoded,
                "confidence": 0.95}])
        sug = run["suggestions"][0]
        ai_svc.reject_suggestion(p, sug["id"], note=encoded_key)
        consent2 = privacy.create_consent(
            p, participant_code="P02", participant_name="H\u00e9l\u00e8ne",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, encoded,
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        rep = reports.save_report(
            p, "Nested", encoded, format="json",
            config={"blocks": ["ai_statement"]})
        privacy.withdraw_consent(p, consent2["id"])
        for text in (identity_svc.get_statement_draft(p)["text"],
                     (reports.get_report(p, rep["item_id"]) or {}).get("content", ""),
                     json.dumps(ai_svc.get_suggestion(p, sug["id"])),
                     p.query_one("SELECT output FROM ai_runs WHERE id = ?",
                                 (run["run"]["id"],))["output"],
                     " ".join(r["detail"] or "" for r in p.query(
                         "SELECT detail FROM event_log"))):
            assert "H\u00e9l\u00e8ne" not in text

        # HTML encoded masks/paths and single-char path must be scrubbed.
        privacy.create_consent(
            p, participant_code="P03", participant_name="H\u00e9l\u00e8ne",
            purposes=["analysis"])
        identity_svc.save_statement_draft(
            p, "H&eacute;l&egrave;ne reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        masked2 = json.loads(exports.build_export(
            p, "json", config={"redaction": "masked",
                               "blocks": ["ai_statement"]}).data)
        assert "H\u00e9l\u00e8ne" not in json.dumps(masked2["ai_statement"])
        assert "H&eacute;" not in json.dumps(masked2["ai_statement"])
        consent3 = next(c for c in privacy.list_consents(p)
                        if c["participant_code"] == "P03")
        identity_svc.save_statement_draft(
            p, "H&eacute;l&egrave;ne reviewed.",
            expected_revision=identity_svc.get_statement_draft(p)["revision"])
        privacy.withdraw_consent(p, consent3["id"])
        assert identity_svc.get_statement_draft(p)["text"] == "[redacted]"

        priv = sources.add_text(p, "Keep2", "keep2", expected_privacy_revision=p.settings().get("privacy_revision", 0))
        consent4 = privacy.create_consent(
            p, participant_code="P04", participant_name="O'Connor",
            purposes=["analysis"])
        parent = reports.save_report(
            p, "Methods O&#00039;Connor", "neutral", format="md",
            config={"blocks": ["ai_statement"]})
        child = reports.save_report(
            p, "Appendix", "neutral", format="md",
            config={"blocks": ["ai_statement"]}, parent_id=parent["item_id"])
        privacy.withdraw_consent(p, consent4["id"])
        rows = {r["item_id"]: r for r in reports.list_reports(p)}
        assert "O&#00039;Connor" not in json.dumps(rows)
        assert rows[child["item_id"]]["hierarchical_name"].endswith("\\Appendix")

        consent5 = privacy.create_consent(
            p, participant_code="P05", participant_name="\u738b",
            purposes=["analysis"])
        parent2 = reports.save_report(
            p, "Methods Dr\u738b", "neutral", format="md",
            config={"blocks": ["ai_statement"]})
        child2 = reports.save_report(
            p, "Appendix", "neutral", format="md",
            config={"blocks": ["ai_statement"]}, parent_id=parent2["item_id"])
        privacy.withdraw_consent(p, consent5["id"])
        rows2 = {r["item_id"]: r for r in reports.list_reports(p)}
        assert "\u738b" not in json.dumps(rows2)
        assert rows2[child2["item_id"]]["hierarchical_name"].endswith("\\Appendix")

        # Deleting an AI source removes its suggestion/reference UUIDs from events.
        ids = _setup(p)
        confirmed = _ai_confirm(p, ids, "fishing", "Fishing")
        consent6 = privacy.create_consent(
            p, participant_code="P06", purposes=["analysis"],
            source_ids=[ids["src"]])
        privacy.withdraw_consent(p, consent6["id"])
        event_text = " ".join(
            r["detail"] or "" for r in p.query("SELECT detail FROM event_log"))
        assert confirmed["sid"] not in event_text
        assert confirmed["reference"]["id"] not in event_text
        assert priv  # keep source
    finally:
        p.close()


def test_unrelated_withdrawal_preserves_draft_owner_and_nul_source_bounds(tmp_path):
    p = Project.create(tmp_path / "round6b.qlx", "Round6b")
    try:
        owner = _owner(p)
        saved = identity_svc.save_statement_draft(
            p, "Neutral narrative",
            expected_revision=identity_svc.get_statement_draft(p)["revision"],
            user_id=owner)
        assert saved["draft"]["updated_by"] == owner
        consent = privacy.create_consent(
            p, participant_code="P01", notes="0000", purposes=["analysis"])
        privacy.withdraw_consent(p, consent["id"])
        draft = identity_svc.get_statement_draft(p)
        assert draft["updated_by"] == owner
        assert draft["text"] == "Neutral narrative"

        src = sources.add_text(
            p, "Nul", "a\x00bc",
            expected_privacy_revision=p.settings().get("privacy_revision", 0))
        code = coding.create_code(p, "C")["id"]
        coding.code_span(p, code, src["item_id"], 2, 2, created_by=owner)
        cov = coding.coverage_for_code(p, code)
        assert cov["chars_coded"] == 2
        summary = next(c for c in coding.code_summary(p) if c["code_id"] == code)
        assert summary["coded_chars"] == 2
        bundle = json.loads(exports.build_export(p, "json").data)
        cb = next(c for c in bundle["codebook"] if c["id"] == code)
        assert cb["coded_chars"] == 2
    finally:
        p.close()


def test_statement_pdf_export(tmp_path):
    import io as _io
    from pypdf import PdfReader
    p = Project.create(tmp_path / "stmt-pdf.qlx", "Statement PDF")
    try:
        logbook_pdf = identity_svc.export_use_statement(p, "pdf")
        assert logbook_pdf.media_type == "application/pdf"
        assert logbook_pdf.filename.endswith(".pdf")
        assert logbook_pdf.data.startswith(b"%PDF-")
        text = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(_io.BytesIO(logbook_pdf.data)).pages)
        assert "AI Use Statement" in text
        with pytest.raises(ValueError):
            identity_svc.export_use_statement(p, "exe")
    finally:
        p.close()


def test_statement_export_openapi_parameters_and_pdf(tmp_path):
    path = tmp_path / "stmt-openapi.qlx"
    p = Project.create(path, "Statement OpenAPI")
    p.close()
    client = TestClient(create_app(path))
    spec = client.get("/api/v1/openapi.json").json()["paths"][
        "/api/v1/ai/use-statement/export"]["get"]
    params = {x["name"]: x for x in spec["parameters"]}
    assert params["format"]["required"] is True
    assert "pdf" in params["format"]["schema"]["enum"]
    assert "application/pdf" in spec["responses"]["200"]["content"]
    r = client.get("/api/ai/use-statement/export?format=pdf")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/pdf")
