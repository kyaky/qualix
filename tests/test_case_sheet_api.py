"""Classification sheet export/import API contracts (GAP-CASE-09)."""

from __future__ import annotations

import csv
import io
import zipfile

from qualix.db import Project
from qualix.services import cases, privacy, privacy_guard, sources


def _seed(tmp_path):
    path = tmp_path / "sheet.qlx"
    p = Project.create(path, "Sheet")
    try:
        cls = cases.create_classification(p, "Participants", kind="case")
        site = cases.create_attribute(p, cls["id"], "Site", data_type="single_select")
        age = cases.create_attribute(p, cls["id"], "Age", data_type="number")
        tags = cases.create_attribute(p, cls["id"], "Tags", data_type="multi_select")
        for opt in ("North", "South"):
            p.execute(
                """INSERT INTO attribute_options
                   (id, attribute_id, label, value_key, ordinal, option_kind,
                    active, created_at, modified_at)
                   VALUES (?,?,?,?,?, 'value', 1, '2026-01-01T00:00:00Z',
                           '2026-01-01T00:00:00Z')""",
                (f"opt-{opt}", site["id"], opt, opt,
                 0 if opt == "North" else 1))
        for opt in ("Youth", "Elder"):
            p.execute(
                """INSERT INTO attribute_options
                   (id, attribute_id, label, value_key, ordinal, option_kind,
                    active, created_at, modified_at)
                   VALUES (?,?,?,?,0,'value',1,'2026-01-01T00:00:00Z',
                           '2026-01-01T00:00:00Z')""",
                (f"opt-{opt}", tags["id"], opt, opt))
        p.commit()
        ken = cases.create_case(p, "Ken Nakamura", alias="Ken")
        cases.set_value(p, site["id"], ken["id"], "North")
        cases.set_value(p, age["id"], ken["id"], 42)
        cases.set_value(p, tags["id"], ken["id"], "Youth", ordinal=0)
        cases.set_value(p, tags["id"], ken["id"], "Elder", ordinal=1)
    finally:
        p.close()
    return path, cls, site, age, tags, ken


def test_sheet_export_csv_xlsx_and_masked_redaction(tmp_path):
    from starlette.testclient import TestClient
    from qualix.web.app import create_app

    path, cls, _site, _age, _tags, ken = _seed(tmp_path)
    client = TestClient(create_app(path))
    try:
        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet?format=csv")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert rows[0] == ["item_id", "name", "alias", "Site", "Age", "Tags"]
        assert len(rows) == 2
        assert rows[1][:3] == [ken["id"], "Ken Nakamura", "Ken"]
        assert rows[1][3] == "North"
        assert rows[1][4] == "42"
        assert rows[1][5] == "Youth; Elder"

        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet?format=xlsx")
        assert r.status_code == 200, r.text
        assert r.content[:2] == b"PK"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            assert "xl/worksheets/sheet1.xml" in zf.namelist()

        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet"
                       "?format=csv&redaction=masked")
        assert r.status_code == 200, r.text
        text = r.content.decode("utf-8-sig")
        assert "Ken" not in text
        assert "Nakamura" not in text
        assert ken["id"] in text
        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet?format=bogus")
        assert r.status_code == 400
    finally:
        client.close()


def test_sheet_preview_apply_options_new_case_and_undo(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import Project as P
    from qualix.web.app import create_app

    path, cls, _site, _age, _tags, ken = _seed(tmp_path)
    client = TestClient(create_app(path))
    try:
        csv_body = (
            "name,alias,Site,Age,Tags,Ignored\n"
            "Ken Nakamura,Kenny,South,43,Youth,\n"
            "Wanda New,W,West,not-a-number,,\n"
        ).encode("utf-8")
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("import.csv", csv_body, "text/csv")},
                        data={"create_missing": "true", "unknown_option": "error"})
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["ignored_columns"] == ["Ignored"]
        assert prev["create_items"] == 1
        assert prev["update_items"] == 1
        assert prev["can_apply"] is False
        assert prev["errors"]
        assert prev["new_options"] == 0

        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("import.csv", csv_body, "text/csv")},
                        data={"create_missing": "true", "unknown_option": "create"})
        prev = r.json()
        assert prev["can_apply"] is False
        assert prev["new_options"] == 1
        csv_ok = (
            "name,alias,Site,Age,Tags\n"
            "Ken Nakamura,Kenny,South,43,Youth; Elder\n"
            "Wanda New,W,West,31,Youth\n"
        ).encode("utf-8")
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("import.csv", csv_ok, "text/csv")},
                        data={"create_missing": "true", "unknown_option": "create"})
        prev = r.json()
        assert prev["can_apply"] is True
        assert prev["rows"] == 2
        assert prev["create_items"] == 1
        assert prev["new_options"] == 1

        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/import",
                        files={"file": ("import.csv", csv_ok, "text/csv")},
                        data={"create_missing": "true", "unknown_option": "create",
                              "expected_privacy_revision": "0"})
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["created_items"] == 1
        assert result["created_options"] == 1
        assert result["updated_items"] == 1

        r = client.get("/api/v1/cases")
        cases_rows = r.json()["cases"]
        wanda = next(c for c in cases_rows if c["item"]["name"] == "Wanda New")
        assert wanda["item"]["props"]["alias"] == "W"
        vals = {v["attribute_name"]: v for v in wanda["values"]}
        assert vals["Site"]["value_text"] == "West"
        assert vals["Age"]["value_number"] == 31.0

        r = client.post("/api/v1/undo")
        assert r.status_code == 200 and r.json()["undone"] is True
        r = client.get("/api/v1/cases")
        assert all(c["item"]["name"] != "Wanda New" for c in r.json()["cases"])

        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/import",
                        files={"file": ("import.csv", csv_ok, "text/csv")},
                        data={"expected_privacy_revision": "99"})
        assert r.status_code == 409, r.text
    finally:
        client.close()


def test_sheet_privacy_redaction_roundtrip_and_p1_regressions(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import Project as P
    from qualix.web.app import create_app

    path, cls, site, age, tags, ken = _seed(tmp_path)
    p = P.open(path)
    try:
        cases.update_case(p, ken["id"], alias="Q")
        note = cases.create_attribute(p, cls["id"], "Note", data_type="text")
        cases.set_value(p, note["id"], ken["id"], "Interview with Q. Q spoke.")
        cases.set_value(p, age["id"], ken["id"], -42)
        p.commit()
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        # Consented export with no consent records yields only the header.
        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet"
                       "?format=csv&redaction=consented")
        assert r.status_code == 200, r.text
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert len(rows) == 1
        assert "-sheet-consented" in r.headers["content-disposition"]

        # Masked export masks aliases inside free text and preserves negative
        # numbers without a formula-safety apostrophe.
        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet"
                       "?format=csv&redaction=masked")
        text = r.content.decode("utf-8-sig")
        assert "Ken" not in text
        assert "Interview with Q" not in text
        assert "CASE-01" in text
        assert "'-42" not in text
        assert "-42" in text
        assert "__qualix_redaction" in text
        assert "-sheet-masked" in r.headers["content-disposition"]

        # Re-importing an unchanged masked export is refused before parsing,
        # even when the file has been renamed.
        masked_name = r.headers["content-disposition"].split('filename="')[1].split('"')[0]
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": (masked_name, r.content, "text/csv")},
                        data={"create_missing": "false", "unknown_option": "error"})
        assert r.status_code == 400, r.text
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("edited.csv", text.encode(), "text/csv")},
                        data={"create_missing": "false", "unknown_option": "error"})
        assert r.status_code == 400, r.text

        # Non-finite numbers are rejected.
        csv_inf = f"item_id,name,Age\n{ken['id']},Ken Nakamura,1e999\n".encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("inf.csv", csv_inf, "text/csv")})
        prev = r.json()
        assert prev["can_apply"] is False
        assert any("invalid number" in e["error"] for e in prev["errors"])

        # Duplicate existing rows (name-only or mixed id/name) are rejected.
        csv_dupe = ("name,Age\nKen Nakamura,1\nKen Nakamura,2\n").encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("dupe.csv", csv_dupe, "text/csv")})
        prev = r.json()
        assert prev["can_apply"] is False
        assert any("duplicate row" in e["error"] for e in prev["errors"])
        csv_mix = (f"item_id,Age\n{ken['id']},1\nKen Nakamura,2\n").encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("mix.csv", csv_mix, "text/csv")})
        prev = r.json()
        assert prev["can_apply"] is False

        # Negative-number round-trip.
        csv_neg = b"item_id,name,Age\n" + f"{ken['id']},Ken Nakamura,-42\n".encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("neg.csv", csv_neg, "text/csv")})
        assert r.status_code == 200 and r.json()["can_apply"] is True

        # Duplicate name-only rows are rejected.
        csv_dup = b"name,Site\nNew Case,North\nNew Case,South\n"
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("dup.csv", csv_dup, "text/csv")})
        prev = r.json()
        assert prev["can_apply"] is False
        assert any("duplicate new item" in e["error"] for e in prev["errors"])

        # Ambiguous existing names require item_id.
        p = P.open(path)
        try:
            cases.create_case(p, "Ken Nakamura")
            p.commit()
        finally:
            p.close()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("amb.csv", b"name,Site\nKen Nakamura,North\n",
                                        "text/csv")})
        prev = r.json()
        assert prev["can_apply"] is False
        assert any("ambiguous name" in e["error"] for e in prev["errors"])

        # Multi-select replacement and clear policy.
        csv_ms = (f"item_id,name,Tags\n{ken['id']},Ken Nakamura,Elder\n").encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/import",
                        files={"file": ("ms.csv", csv_ms, "text/csv")},
                        data={"expected_privacy_revision": "0"})
        assert r.status_code == 200, r.text
        p = P.open(path)
        try:
            vals = [row["value_text"] for row in p.query(
                "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
                "AND item_id = ? ORDER BY ordinal", (tags["id"], ken["id"]))]
            assert vals == ["Elder"]
        finally:
            p.close()
        csv_clear = (f"item_id,name,Tags\n{ken['id']},Ken Nakamura,UnknownTag\n").encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/import",
                        files={"file": ("clr.csv", csv_clear, "text/csv")},
                        data={"unknown_option": "clear",
                              "expected_privacy_revision": "0"})
        assert r.status_code == 200, r.text
        p = P.open(path)
        try:
            vals = [row["value_text"] for row in p.query(
                "SELECT value_text FROM attribute_values WHERE attribute_id = ? "
                "AND item_id = ?", (tags["id"], ken["id"]))]
            assert vals == []
        finally:
            p.close()
    finally:
        client.close()


def test_sheet_new_case_membership_and_option_removed_on_undo(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import Project as P
    from qualix.web.app import create_app

    path, cls, site, _age, _tags, _ken = _seed(tmp_path)
    client = TestClient(create_app(path))
    try:
        csv_body = b"name,Site\nNo Values Case,\nNew Option Case,Brand New\n"
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("new.csv", csv_body, "text/csv")},
                        data={"unknown_option": "create"})
        assert r.status_code == 200 and r.json()["can_apply"] is True, r.text
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/import",
                        files={"file": ("new.csv", csv_body, "text/csv")},
                        data={"unknown_option": "create",
                              "expected_privacy_revision": "0"})
        assert r.status_code == 200, r.text
        p = P.open(path)
        try:
            members = {row["item_id"] for row in p.query(
                "SELECT item_id FROM classifications_members "
                "WHERE classification_id = ?", (cls["id"],))}
            no_vals = p.query_one("SELECT id FROM items WHERE name = ?", ("No Values Case",))
            assert no_vals is not None and no_vals["id"] in members
            opt = p.query_one("SELECT id FROM attribute_options WHERE attribute_id = ? "
                              "AND label = ?", (site["id"], "Brand New"))
            assert opt is not None
        finally:
            p.close()
        r = client.post("/api/v1/undo")
        assert r.status_code == 200, r.text
        p = P.open(path)
        try:
            assert p.query_one("SELECT id FROM items WHERE name = ?", ("No Values Case",)) is None
            assert p.query_one("SELECT id FROM attribute_options WHERE attribute_id = ? "
                               "AND label = ?", (site["id"], "Brand New")) is None
            assert p.self_check()["ok"] is True
        finally:
            p.close()
    finally:
        client.close()


def test_sheet_unicode_alias_normalization_and_duplicate_headers(tmp_path):
    import unicodedata

    from starlette.testclient import TestClient
    from qualix.db import Project as P
    from qualix.web.app import create_app

    path, cls, _site, age, _tags, ken = _seed(tmp_path)
    p = P.open(path)
    try:
        cases.update_case(p, ken["id"], alias="Zoë")
        note = cases.create_attribute(p, cls["id"], "Note", data_type="text")
        cases.set_value(p, note["id"], ken["id"],
                        unicodedata.normalize("NFD", "Interview with Zoë."))
        weiss = cases.create_case(p, "Weiß Case", alias="Weißmann")
        ipek = cases.create_case(p, "İpek Case", alias="İpek")
        cases.set_value(p, note["id"], weiss["id"],
                        "Interview with Weißmann, WEISSMANN and WEISS CASE.")
        cases.set_value(p, note["id"], ipek["id"],
                        "Met İpek, İPEK and i\u0307pek.")
        hof = cases.create_case(p, "WEISS HOFMANN")
        cases.set_value(p, note["id"], hof["id"],
                        "Interview with WEISS HOFMANN and Weiß Hofmann.")
        isik = cases.create_case(p, "Işık Case", alias="Işık")
        cases.set_value(p, note["id"], isik["id"],
                        "Met Işık and IŞIK and ışık.")
        # Two distinct attribute names that differ only by case.
        upper = cases.create_attribute(p, cls["id"], "AGE", data_type="number")
        cases.create_attribute(p, cls["id"], "Score", data_type="number")
        cases.set_value(p, age["id"], ken["id"], 42)
        cases.set_value(p, upper["id"], ken["id"], 7)
        p.commit()
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        # Decomposed text cannot bypass alias masking in masked exports.
        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet"
                       "?format=csv&redaction=masked")
        assert r.status_code == 200, r.text
        text = unicodedata.normalize("NFC", r.content.decode("utf-8-sig"))
        assert "Zoë" not in text
        assert "CASE-01" in text
        # Full Unicode case variants (ß/SS, İ/i+dot) of aliases and case
        # names are masked too.
        assert "Weißmann" not in text
        assert "WEISSMANN" not in text
        assert "WEISS CASE" not in text
        assert "İPEK" not in text
        assert "i\u0307pek" not in text
        assert "WEISS HOFMANN" not in text
        assert "Weiß Hofmann" not in text
        assert "Işık" not in text
        assert "IŞIK" not in text
        assert "ışık" not in text

        # Unchanged export with distinct Age/AGE attributes round-trips by
        # exact header name without cross-populating the other attribute.
        plain = client.get(f"/api/v1/classifications/{cls['id']}/sheet?format=csv")
        assert plain.status_code == 200, plain.text
        assert ",Age,Tags,Note,AGE,Score" in plain.content.decode("utf-8-sig")
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("same.csv", plain.content, "text/csv")},
                        data={"create_missing": "false"})
        assert r.status_code == 200, r.text
        prev = r.json()
        assert prev["can_apply"] is True, prev["errors"]

        # Two columns that resolve to the same attribute are rejected.
        dup = f"item_id,Score,SCORE\n{ken['id']},1,2\n".encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("dupcol.csv", dup, "text/csv")})
        assert r.status_code == 400, r.text
        assert "duplicate attribute column" in r.text

        # A header matching two attributes case-insensitively is ambiguous.
        amb = f"item_id,agE\n{ken['id']},1\n".encode()
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("ambcol.csv", amb, "text/csv")})
        assert r.status_code == 400, r.text
        assert "ambiguous attribute column" in r.text

        # Repeated reserved columns are rejected.
        dup_name = b"name,name\nKen Nakamura,X\n"
        r = client.post(f"/api/v1/classifications/{cls['id']}/sheet/preview",
                        files={"file": ("dupname.csv", dup_name, "text/csv")})
        assert r.status_code == 400, r.text
    finally:
        client.close()


def test_sheet_alias_vs_case_name_email_and_unicode_pii(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import Project as P
    from qualix.web.app import create_app

    path, cls, _site, _age, _tags, _ken = _seed(tmp_path)
    p = P.open(path)
    try:
        note = cases.create_attribute(p, cls["id"], "Note", data_type="text")
        weiss = cases.create_case(p, "WEISS", alias="Weiß Hofmann")
        cases.set_value(p, note["id"], weiss["id"], "Met Weiß Hofmann.")
        li = cases.create_case(p, "Li")
        consent = privacy.create_consent(
            p, participant_code="BB", participant_name="Li",
            contact="known@example.org", purposes=["sharing"])
        privacy.link_cases(p, consent["id"], [li["id"]])
        cases.set_value(p, note["id"], li["id"],
                        "Email jules.meyer@example.li, "
                        "jules.meyer.known@example.org, "
                        "siobhan.o'known@example.org, "
                        "jules.meyer%known@example.org, "
                        "jules.meyer!tag@example.org, "
                        "alice@example.org/known@example.org, "
                        "bob@secret.net|carol@example.org.")
        jules = cases.create_case(p, "Jules", alias="Jules Meyer")
        cases.set_value(p, note["id"], jules["id"],
                        "alice@example.org\u00a0Jules Meyer and "
                        "Jules Meyer\u00a0alice@example.org and "
                        "alice@example.org、bob@secret.net and "
                        "Jules Meyer/alice@example.org, "
                        "Jules Meyer|bob@secret.net, "
                        "Jules Meyer&alice@example.org, "
                        "Jules Meyer+alice@example.org, "
                        "'Jules Meyer', alice@example.org&Jules Meyer and "
                        "Jules Meyer-alice@example.org.")
        uni = cases.create_case(p, "Unicode Email")
        cases.set_value(p, note["id"], uni["id"],
                        "Write to jörg.meyer@example.org, rené@example.org, "
                        "jules.meyer@example.xn--p1ai, alice@example.भारत, "
                        "प्रिया@example.org, siobhan.o'connor@example.org, "
                        "siobhan.o’known@example.org, jules.meyer@l·l.cat, "
                        "\"jane doe\"@example.org, "
                        "jane.doe@www.example.org, "
                        "jane.doe+www.news@example.org, "
                        "jane.doe&www.news@example.org, "
                        "jane.doe!www.news@example.org, "
                        "jane.doe'www.news@example.org, "
                        "jane.doe’www.news@example.org, "
                        "jane.doe@EXAMPLE.XN--P1AI, "
                        "alice@example.org-01, "
                        "jane.doe@EXAMPLE.XN--P1AI-02, "
                        "profile=https://example.org/PatientJones, "
                        "See *https://example.org/PatientJones*, "
                        "profile=www.example.org/SecretSmith, "
                        "profile=www.example.org?email=alice@example.org&name=SecretGreen, "
                        "https://example.org/records/*/PatientBlack, "
                        "jane.doe+www.news?tag@example.org,https://example.org/PatientJones, "
                        "jane.doe+www.news?tag@example.org,HTTPS://example.org/PatientRose, "
                        "jane.doe@www.example.org&bob@secret.net, "
                        "https://example.org/PatientBlue?next=https://, "
                        "profile=www.example.org?email=alice@example.org"
                        "&cc=bob@secret.net&patient=PatientWhite, "
                        "jane.doe+www.news?tag@example.org;active, "
                        "jane.doe@www.example.org(https://example.org/PatientBlue), "
                        "-www.example.org?email=alice@example.org&cc=bob@secret.net&patient=PatientWhite, "
                        "profile=www.example.org?email=alice@example.org;patient=PatientWhite, "
                        "jane.doe@www.example.org/active, "
                        "jane.doe+www.news?tag@example.org&active, "
                        "jane.doe=www.news?tag@example.org,carol@example.org, "
                        "jane.doe+www.news?tag@example.org(https://example.org/PatientBlue), "
                        "www.example.org—https://clinic.org/PatientBlue, "
                        "www.example.org、https://clinic.org/PatientRed, "
                        "www.example.org，https://clinic.org/PatientGrey, "
                        "www.example.org./PatientWhite, "
                        "www.example.org.:443/PatientGreen, "
                        "jane.doe/clinic@example.org, "
                        "jane.doe|work@example.org, "
                        "alice@example.org-PatientWhite,bob@example.org, "
                        "www.example.org-https://clinic.org/PatientAmber, "
                        "www.example.org_https://clinic.org/PatientPink, "
                        "www.example。org/PatientViolet, "
                        "jane.doe@clinic。org, "
                        "alice@example.org-PatientGold、bob@example.org, "
                        "alice@example.org-PatientCoral，bob@example.org, "
                        "jane.doe@[192.0.2.10], "
                        "jane.doe@[IPv6:2001:db8::1], "
                        "@https://example.org/PatientYellow, "
                        "@www.example.org/PatientSilver, "
                        "www.example.org_www.clinic.org/PatientTeal, "
                        "www.mywww.example.org/PatientMagenta, "
                        "www。example。org/PatientLavender, "
                        "www.example．org/PatientOrange, "
                        "jane.doe@clinic．org, jane.doe@clinic｡org, "
                        "alice@example.org-PatientBrown；bob@example.org, "
                        "alice@example.org-PatientPearl،bob@example.org, "
                        "jane.doe@[IPv6:::ffff:192.0.2.10], "
                        "jane.doe@[IPv6:2001:db8::192.0.2.10], "
                        "alice@example.org-PatientBrown｡bob@example.org, "
                        "alice@example.org-PatientPearl．bob@example.org, "
                        "alice@example.org-PatientAmber(bob@example.org), "
                        "alice@example.org-PatientMüller, "
                        "alice@example.org-Élodie, "
                        "jane.doe@[IPv6:::ffff:192.0.2.10]-PatientTeal, "
                        "alice@[192.0.2.1]-PatientGreen, "
                        "alice@example.org-प्रिया, "
                        "alice@example.org-प्रकाश, "
                        "alice@example.org-PatientSmith[bob@example.org], "
                        "alice@example.org-PatientGold（bob@example.org）, "
                        "jane.doe@[IPv6:2001:db8::1]です, "
                        "jane.doe@[192.0.2.1]さん, "
                        'Contact"bob smith"@example.org, '
                        '連絡先"jane doe"@example.org, '
                        "alice@example.org-PatientStone<bob@example.org>, "
                        "alice@example.org-PatientNash【bob@example.org】, "
                        "jane.doe@می\u200cخواهم.ir, "
                        "jane.doe@श्रीमान्\u200dजी.in, "
                        "سارا\u200cاحمدی@example.org, "
                        "alice@example.org-سارا\u200cاحمدی, "
                        "jane.doe@example.org· Contact, "
                        '"jane doe"@example.org· Office, '
                        "jane.doe@カタ・カナ.jp, "
                        "jane.doe@ד״ר.co.il, "
                        "jane.doe@ג׳ון.co.il, "
                        "maría‐garcía@example.org, "
                        "田中・太郎@example.org, "
                        "ג׳ון@example.org, "
                        "patient‑smith@example.org, "
                        "alice@example.org-PatientHill［bob@example.org］, "
                        "alice@example.org-PatientLake“bob@example.org”, "
                        "alice@example.org-PatientWest«bob@example.org», "
                        'alice@example.org-PatientJones:"bob"@example.org, '
                        "jane.doe@͵αθήνα.gr, "
                        "maría．garcía@example.org, "
                        "山田＿太郎@example.org, "
                        "alice@example.org-PatientMay｢bob@example.org｣, "
                        "alice@example.org-PatientGrey､bob@example.org, "
                        "alice@example.org-PatientKing„bob@example.org“, "
                        "alice@example.org-PatientO’Neill, "
                        "alice@example.org-PatientD'Angelo, "
                        "jane.doe@foo－bar.org, "
                        "maría！garcía@example.org, "
                        "山田＃太郎@example.org, "
                        "alice@example.org-PatientGrey…bob@example.org, "
                        "alice@example.org-PatientSmith〖bob@example.org〗, "
                        "alice@example.org-PatientO‘Connell, "
                        "jane.doe@foo﹣bar.org, "
                        "jane.doe@foo\u00adbar.org, "
                        "jane.doe@foo\u200bbar.org, "
                        "siobhan.o‘connor@example.org, "
                        "maría﹣garcía@example.org, "
                        "alice@example.org－PatientBrown, "
                        "alice@example.org‑PatientGreen, "
                        "alice@example.org-PatientGold〘bob@example.org〙, "
                        "alice@example.org-PatientLake〚bob@example.org〛, "
                        "alice@example.org-PatientRed•bob@example.org, "
                        "alice@example.org-PatientSmith‘bob@example.org’, "
                        "jane.doe@example.c\u200bom, "
                        "amy.lee@example.o\u00adrg, "
                        "jane.doe@example.c\u2060om, "
                        "jane.doe@example.c\ufeffom, "
                        "jane.doe@foo\u180ebar.org, "
                        "jane.doe@foo™bar.org, "
                        "jane.doe@foo℡bar.org, "
                        "siobhan\u200bconnor@example.org, "
                        "maría\u00adgarcía@example.org, "
                        "alice@example.org-PatientGray●bob@example.org, "
                        "alice@example.org-PatientRose‣bob@example.org, "
                        "alice@example.org\u200b-PatientKelly, "
                        "alice@example.org-PatientO’Neil●bob@example.org, "
                        "jane.doe@example.c\u2063om, "
                        "amy.lee@foo\u2062bar.org, "
                        "jane.doe@foo℠bar.org, "
                        "jane.doe@foo№bar.org, "
                        "jane.doe@fooⓐbar.org, "
                        "siobhan\u2063connor@example.org, "
                        "maría\u200egarcía@example.org, "
                        "alice@example.org-PatientGray▪bob@example.org, "
                        "alice@example.org-PatientRose⁃bob@example.org, "
                        "alice@example.org-PatientO’Neil∙bob@example.org, "
                        "janet.doe@ex\U0001CCD6mple.org, "
                        "nora@example.xn--p1\U0001CCD6i-PatientGreen, "
                        "nora@example.xn--p1\u24d0i-PatientBlue, "
                        "PatientBlack\u2024lee@example.org, "
                        "PatientWhite\uFE52lee@example.org, "
                        "nora@example.xn--p1\u0600ai-PatientGreen, "
                        "paul@example.xn--p1\U000110BDai-PatientWhite, "
                        "carol@foo\U0001345Fbar.org, "
                        "PatientAmber\U0001CCD6lee@example.org, "
                        "PatientGray\uFE62lee@example.org, "
                        "PatientRose\uFE4Dlee@example.org, "
                        "nora@example.xn--p1\u24d0i-O’Connell, "
                        "PatientBlack@example\u2024org, "
                        "PatientWhite@example\uFE52org, "
                        "PatientGreen\uFF20example.org, "
                        "PatientBlue\uFE6Bexample.org, "
                        "PatientRed\uFE33lee@example.org, "
                        "PatientIvy@example.\U0001CCD6u, "
                        "nora@example.xn--p1\u24d0i--PatientSmith, "
                        "PatientBlue@[192\uFE520\uFE522\uFE521], "
                        "PatientGreen@[192\uFF0E0\uFF0E2\uFF0E1], "
                        "PatientRose\u1806lee@example.org, "
                        "PatientBlue@[IPv6:::ffff:192\uFF0E0\uFF0E2\uFF0E1], "
                        "PatientGreen@\uFF3B192\uFF0E0\uFF0E2\uFF0E1\uFF3D, "
                        "PatientRose@[192\u1806.0.2.1], "
                        "PatientRed@[IPv6:2001:db\u200B8::1], "
                        "PatientGold@[IPv6:::ffff:19\u20602.0.2.1], "
                        "PatientPink@[192.\u18060.2.1], "
                        "PatientGrey@[19\u200B2.0.2.1], "
                        "PatientBlack@[IPv6:2001:db8::1]\u1806, "
                        "PatientOrange@[IPv6:::ffff:192\uFF0E0\uFF0E2\uFF0E1]\u200B, "
                        "PatientD@\u200B[192.0.2.1], "
                        "PatientE@\u2060[IPv6:2001:db8::1], "
                        "PatientA@[\u200BIPv6:2001:db8::1], "
                        "PatientB@[IP\u2060v6:2001:db8::1], "
                        "PatientC@[IPv6\u1806:2001:db8::1], "
                        "PatientGrey@[19\u034F2.0.2.1], "
                        "PatientBlue@[IPv6:2001:db\uFE0F8::1], "
                        "PatientRose@[IPv6:2001:db\uFF18::1], "
                        "PatientCyan@[IPv6:2001\uFF1Adb8::1], "
                        "PatientGreen@[IPv6:::ffff:\uFF11\uFF19\uFF12.0.2.1], "
                        "PatientAmber@\u034F[192.0.2.1], "
                        "PatientIndigo@\uFE0F[IPv6:2001:db8::1], "
                        "nora@example.xn--p1\u24D0i-Anne·PatientSmith, "
                        "nora@example.xn--p1\u24D0i-PatientLake\\bob@example.org, "
                        "alice@[192.0.2.1]-Anne．PatientJones, "
                        "PatientIndigo@\u115F[IPv6:2001:db8::1], "
                        "PatientIndigo@\u1160[IPv6:2001:db8::1], "
                        "PatientIndigo@\u3164[IPv6:2001:db8::1], "
                        "PatientIndigo@\uFFA0[IPv6:2001:db8::1], "
                        "alice@[192.0.2.1]-Anne\u2024PatientJones, "
                        "PatientIndigo@\u2800[IPv6:2001:db8::1], "
                        "PatientBlack@[IPv6:2001:db8::1]\u115F, "
                        "PatientIndigo@\u0890[IPv6:2001:db8::1], "
                        "PatientIndigo@\u0891[IPv6:2001:db8::1], "
                        "alice@[192.0.2.1]-Anne\uFE52M\u2024PatientJones, "
                        "alice@[192.0.2.1]-Anne\u3002PatientJones, "
                        "alice@[192.0.2.1]-Anne\uFF0EPatientJones, "
                        "alice@[192.0.2.1]-Anne\uFF61PatientJones, "
                        "alice@[192.0.2.1],bob@PatientJones.org, "
                        "alice@[192.0.2.1],\"Bob PatientJones\"@example.org, "
                        "alice@[192.0.2.1]-Anne\uFE52PatientJones, "
                        "alice@[192.0.2.1],\"Bob[staff] PatientJones\"@example.org, "
                        "alice@example.org,\"Bob[staff] PatientJones\"@example.org, "
                        "alice@[192.0.2.1],\u3164PatientJones@example.org, "
                        "alice@[192.0.2.1],\u115FPatientJones@example.org, "
                        "alice@[192.0.2.1],\u1160PatientJones@example.org, "
                        "alice@[192.0.2.1],\uFFA0PatientJones@example.org, "
                        "nora@example.xn--p1\u24d0i-\u2019PatientSmith, "
                        "alice@[192.0.2.1]\u200b-PatientHall, "
                        "alice@example.xn--p1ai\u200b-PatientKelly, "
                        "alice@example.org\u2063-PatientStone, "
                        "jane.doe@example.ⓒⓞⓜ, "
                        "amy.lee@example.cⓞm, "
                        "jane.doe@foo㍿bar.org, "
                        "amy.lee@foo㏄bar.org, "
                        "jane.doe@foo\u206abar.org, "
                        "jane.doe@example.c\u206aom, "
                        "siobhan💙connor@example.org, "
                        "maría\u206agarcia@example.org, "
                        "alice@example.org-PatientGray◦bob@example.org, "
                        "alice@example.org-PatientRose◆bob@example.org, "
                        "alice@example.org-PatientO’Neil‧bob@example.org, "
                        "alice@example.org\u206a-PatientHall, "
                        "jane.doe@example.🄲🄾🄼, "
                        "amy.lee@example.c🄾m, "
                        "jane.doe@foo㋐bar.org, "
                        "amy.lee@foo㊤bar.org, "
                        "siobhan⌚connor@example.org, "
                        "maría®garcia@example.org, "
                        "alice@example.org-PatientGray○bob@example.org, "
                        "alice@example.org-PatientRose■bob@example.org, "
                        "alice@example.org-PatientO’Neil◇bob@example.org, "
                        "jane.doe@example.xn--p1\u200bai-PatientLee, "
                        "jane.doe@example.xn--p1ai-PatientO’Neil, "
                        "jane.doe@example.xn--p1ai-Patient_Garcia, "
                        "jane.doe@example.xn--p1ai-張三, "
                        "jane.doe@example.xn--p1ai-Patient.Jones, "
                        "jane.doe@example.xn--p1ai-Patient+Jones, "
                        "alice@example.org-PatientHall‥bob@example.org, "
                        "alice@example.org-PatientHall⁌bob@example.org, "
                        "alice@example.org-PatientHall·bob@example.org, "
                        "alice@example.org-PatientHall、bob@example.org, "
                        "jane.doe@foo\U000e0061bar.org, "
                        "jane.doe@example.c\U0001f600om, "
                        "jane.doe@foo⺁bar.org, "
                        "jane.doe@foo₹bar.org, "
                        "jane.doe@foo㇏bar.org, "
                        "jane.doe@foo⻱bar.org, "
                        "amy@fooߌbar.org, "
                        "'www.example.org/SecretJones', "
                        "-https://example.org/SecretBrown, "
                        "priya.प्रियाwww.news@example.org, "
                        "alice@example.org-01-02, "
                        "jane.smith@example.org-2024-12-01, "
                        "www.example.org?email=alice@example.org&name=SecretGreen, "
                        "anne@example.org-bob@secret.net, "
                        "anne@example.org-follow-up, "
                        "anne@example.org-confirmed, "
                        "anne@example.org-bob.smith@privateclinic.net, "
                        "jane.doe+www.news.daily@example.org, "
                        "jane.doe+www.news?tag@example.org, "
                        "jane.doe+www.news#tag@example.org, "
                        "jane.doe@dept.www.example.org, "
                        "jane.doe}tag@example.org, jane.doe}@example.org, "
                        "jane.doe{work}@example.org, "
                        "jane.doe=tag@example.org, jane.doe?tag@example.org, "
                        "jane.doe=@example.org, jane.doe?@example.org, "
                        "https://example.org/?name=Smith,JohnPrivate, "
                        "https://example.org/?id=123;patient=PatientBlack, "
                        "www.example.org/path;jsessionid=SecretSession, "
                        "jane.doe+www.news@example.org,carol@example.org, "
                        "alice@example.org&known@example.org, "
                        "https://example.org/contact/alice@example.org/PatientJones, "
                        "'https://example.org/PatientJones' or "
                        "https://example.org/O'Connor/PatientJones.")
        shared = privacy.mask_text(p, "Met Weiß Hofmann.")
        assert "Hofmann" not in shared and "Weiß" not in shared
        p.commit()
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        r = client.get(f"/api/v1/classifications/{cls['id']}/sheet"
                       "?format=csv&redaction=masked")
        assert r.status_code == 200, r.text
        text = r.content.decode("utf-8-sig")
        # A longer alias must mask the whole identity, not leave the surname.
        assert "Hofmann" not in text and "Weiß" not in text
        # Short case names must not alter email domains before PII detection.
        assert "jules.meyer" not in text and "example.li" not in text
        assert "known@example.org" not in text and "jules.meyer" not in text
        assert "siobhan.o'" not in text and "meyer%known" not in text
        assert "Jules Meyer" not in text and "\u00a0Jules" not in text
        assert "[email]、[email]" in text
        # International email addresses (Unicode/Devanagari/Punycode) are masked.
        for needle in ("jörg.meyer", "rené", "example.xn--p1ai",
                       "example.भारत", "प्रिया", "siobhan.o'connor",
                       "siobhan.o’", "l·l.cat", '"jane doe"',
                       "PatientJones", "bob@secret.net", "carol@example.org",
                       "jane.doe", "www.example.org", "O'Connor", "Meyer&",
                       "Meyer+", "Meyer'", "XN--P1AI", "PatientJones'",
                       "profile=https", "*https", "example.org-01",
                       "PatientRose", "PatientBlue", "jane.doe@www.example.org",
                       "PatientWhite", "jane.doe+www.news", "PatientRed",
                       "PatientAmber", "PatientPink", "PatientViolet",
                       "PatientGold", "PatientCoral", "PatientYellow",
                       "PatientSilver", "192.0.2.10", "PatientTeal",
                       "PatientMagenta", "PatientLavender", "PatientOrange",
                       "PatientBrown", "PatientPearl", "ffff:192.0.2.10",
                       "2001:db8::192.0.2.10", "PatientMüller", "Élodie",
                       "PatientTeal", "PatientGreen", "PatientAmber",
                       "प्रिया", "प्रकाश", "PatientSmith", "PatientGold", "bob smith", "jane doe",
                       "PatientStone", "PatientNash", "می\u200cخواهم", "श्रीमान्", "سارا",
                       "PatientHill", "PatientLake", "PatientWest", "PatientJones", "maría", "田中", "ג׳ון", "patient",
                       "PatientMay", "PatientGrey", "PatientKing", "O’Neill", "D'Angelo",
                       "foo－bar", "maría！", "山田＃", "PatientSmith〖", "PatientO‘Connell",
                       "foo﹣bar", "siobhan.o‘connor", "PatientBrown", "PatientGreen",
                       "PatientGold〘", "PatientLake〚", "PatientRed•", "PatientSmith‘",
                       "example.c\u200bom", "example.o\u00adrg", "example.c\u2060om",
                       "example.c\ufeffom", "foo\u180ebar", "foo™bar", "foo℡bar",
                       "siobhan\u200bconnor", "maría\u00adgarcía",
                       "PatientGray●", "PatientRose‣", "PatientKelly", "PatientO’Neil●",
                       "example.c\u2063om", "foo\u2062bar", "foo℠bar", "foo№bar", "fooⓐbar",
                       "siobhan\u2063connor", "maría\u200egarcía",
                       "PatientGray▪", "PatientRose⁃", "PatientO’Neil∙", "PatientHall",
                       "example.xn--p1ai\u200b", "PatientStone",
                       "ⓒⓞⓜ", "cⓞm", "foo㍿bar", "foo㏄bar", "foo\u206abar",
                       "example.c\u206aom", "siobhan💙connor", "maría\u206agarcia",
                       "PatientGray◦", "PatientRose◆", "PatientO’Neil‧", "PatientHall",
                       "🄲🄾🄼", "c🄾m", "foo㋐bar", "foo㊤bar", "siobhan⌚connor",
                       "maría®garcia", "PatientGray○", "PatientRose■",
                       "PatientO’Neil◇", "xn--p1\u200bai",
                       "ex\U0001CCD6mple", "p1\U0001CCD6i", "p1\u24d0i",
                       "PatientAmber\U0001CCD6", "PatientGray\uFE62", "PatientRose\uFE4D",
                       "O’Connell", "PatientBlack@example", "PatientWhite@example",
                       "PatientGreen\uFF20", "PatientBlue\uFE6B", "PatientRed\uFE33",
                       "PatientIvy@example", "PatientSmith",
                       "PatientBlue@[192\uFE52", "PatientGreen@[192\uFF0E",
                       "PatientRose\u1806", "\u2019PatientSmith",
                       "ffff:192\uFF0E", "\uFF3B192", "192\u1806.0.2.1",
                       "db\u200B8", "19\u20602", "192.\u18060", "19\u200B2",
                       "2001:db8::1]\u1806", "\uFF0E1]\u200B",
                       "PatientD@\u200B", "PatientE@\u2060", "PatientA@[\u200B",
                       "PatientB@[IP\u2060", "PatientC@[IPv6\u1806", "19\u034F2",
                       "db\uFE0F8", "db\uFF18", "2001\uFF1A", "ffff:\uFF11",
                       "PatientAmber@\u034F", "PatientIndigo@\uFE0F",
                       "Anne·PatientSmith", "PatientLake\\", "Anne．PatientJones",
                       "PatientIndigo@\u115F", "PatientIndigo@\u1160", "PatientIndigo@\u3164",
                       "PatientIndigo@\uFFA0", "Anne\u2024PatientJones",
                       "PatientIndigo@\u2800", "PatientIndigo@\u0890", "PatientIndigo@\u0891",
                       "Anne\uFE52M", "Anne\u3002PatientJones", "Anne\uFF0EPatientJones",
                       "Anne\uFF61PatientJones", "bob@PatientJones.org", "Bob PatientJones",
                       "Anne\uFE52PatientJones", "Bob[staff] PatientJones",
                       "PatientBlack\u2024", "PatientWhite\uFE52", "foo\U0001345Fbar",
                       "xn--p1ai-PatientO’Neil", "Patient_Garcia", "張三",
                       "Patient.Jones", "Patient+Jones", "PatientHall‥",
                       "PatientHall⁌", "PatientHall·", "PatientHall、",
                       "foo\U000e0061bar", "example.c\U0001f600om",
                       "foo⺁bar", "foo₹bar", "foo㇏bar", "foo⻱bar", "fooߌbar",
                       "PatientGrey", "PatientGreen", "jane.doe/clinic",
                       "jane.doe|work",
                       "SecretJones", "SecretSmith", "SecretBrown",
                       "priya.", "example.org-01-02", "2024-12-01",
                       "SecretGreen", "anne@example.org", "follow-up",
                       "confirmed", "www.news@example.org", "privateclinic",
                       "JohnPrivate", "PatientBlack", "SecretSession",
                       "jane.doe=tag", "jane.doe?tag", "jane.doe=@",
                       "jane.doe?@"):
            assert needle not in text, needle
        assert "[url]" in text
        assert "[email]" in text
    finally:
        client.close()


def test_sheet_masked_headers_filenames_and_consent_purposes(tmp_path):
    import io as _io
    import csv as _csv
    from starlette.testclient import TestClient
    from qualix.db import Project as P
    from qualix.web.app import create_app

    path, _cls, _site, _age, _tags, _ken = _seed(tmp_path)
    p = P.open(path)
    try:
        cls2 = cases.create_classification(p, "Jane Doe", kind="case")
        contact = cases.create_attribute(
            p, cls2["id"], "Contact helen@example.org", data_type="text")
        diagnosis = cases.create_attribute(
            p, cls2["id"], "Diagnosis", data_type="text")
        leaky = cases.create_case(p, "Jane Doe")
        cases.set_value(p, diagnosis["id"], leaky["id"],
                        "Sensitive diagnosis")
        ok_case = cases.create_case(p, "Ok Person")
        cases.set_value(p, diagnosis["id"], ok_case["id"], "fine")
        consent_ai = privacy.create_consent(
            p, participant_code="AI1", participant_name="Jane Doe",
            purposes=["ai_processing"])
        privacy.link_cases(p, consent_ai["id"], [leaky["id"]])
        consent_sharing = privacy.create_consent(
            p, participant_code="SH1", participant_name="Ok Person",
            purposes=["sharing"])
        privacy.link_cases(p, consent_sharing["id"], [ok_case["id"]])
        # A second case attached to the same source must not inherit the
        # sharing consent that belongs to the other case.
        attached = cases.create_case(p, "Attached")
        cases.set_value(p, diagnosis["id"], attached["id"], "Attached secret")
        privacy.link_cases(p, consent_ai["id"], [attached["id"]])
        src = sources.add_text(
            p, "Shared", "Shared material")
        privacy.link_cases(p, consent_sharing["id"], [ok_case["id"]])
        privacy.link_sources(p, consent_sharing["id"], [src["item_id"]])
        cases.link_sources(p, leaky["id"], [src["item_id"]],
                           link_kind="whole")
        cases.link_sources(p, attached["id"], [src["item_id"]],
                           link_kind="whole")
        # Underscore-delimited identities must mask in attribute values.
        obfuscated = cases.create_case(p, "Underscore case")
        cases.set_value(p, diagnosis["id"], obfuscated["id"],
                        "Interview_Jane Doe_2026 note")
        p.commit()
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        for red in ("consented", "masked"):
            r = client.get(f"/api/v1/classifications/{cls2['id']}/sheet"
                           f"?format=csv&redaction={red}")
            assert r.status_code == 200, r.text
            text = r.content.decode("utf-8-sig")
            disposition = r.headers["content-disposition"]
            # The attribute header email and the classification/case name are
            # masked in headers and in the download filename.
            assert "helen@example.org" not in text
            assert "[email]" in text
            assert "Jane_Doe" not in disposition and "Jane Doe" not in disposition
            rows = list(_csv.reader(_io.StringIO(text)))
            header = rows[0]
            assert header[3] == "Contact [email]"
            if red == "consented":
                # An ai_processing-only grant does not license a sheet export,
                # even when the case shares a consented source.
                assert len(rows) == 2
                assert rows[1][1] not in ("Jane Doe", "AI1", "")
                assert "Sensitive diagnosis" not in text
                assert "Attached secret" not in text
                assert any("fine" in row for row in rows[1:])
            else:
                # Underscore-obfuscated identities mask in masked exports.
                assert "Jane Doe" not in text
                assert "AI1" in text
    finally:
        pass


def test_masked_sheet_underscore_obfuscated_case_name(tmp_path):
    from starlette.testclient import TestClient
    from qualix.db import Project as P
    from qualix.web.app import create_app

    path, _cls, _site, _age, _tags, _ken = _seed(tmp_path)
    p = P.open(path)
    try:
        cls2 = cases.create_classification(p, "Jane_Doe_2026", kind="case")
        contact = cases.create_attribute(
            p, cls2["id"], "Contact_Jane_Doe", data_type="text")
        note = cases.create_attribute(p, cls2["id"], "Note", data_type="text")
        leaky = cases.create_case(p, "Jane Doe")
        consent = privacy.create_consent(
            p, participant_code="AB12", participant_name="",
            purposes=["sharing"])
        privacy.link_cases(p, consent["id"], [leaky["id"]])
        cases.set_value(p, note["id"], leaky["id"], "Jane_Doe_2026 met")
        p.commit()
    finally:
        p.close()
    client = TestClient(create_app(path))
    try:
        for red in ("masked", "consented"):
            r = client.get(f"/api/v1/classifications/{cls2['id']}/sheet"
                           f"?format=csv&redaction={red}")
            assert r.status_code == 200, r.text
            text = r.content.decode("utf-8-sig")
            disposition = r.headers["content-disposition"]
            assert "Jane_Doe" not in text and "Jane_Doe" not in disposition
            assert "Contact_CASE" in text or "Contact_" not in text
            assert "Jane_Doe_2026 met" not in text
    finally:
        pass
