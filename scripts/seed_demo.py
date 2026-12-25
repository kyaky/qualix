"""Seed demo.qlx with a small qualitative study for UI demos and screenshots.

Run from the qualix/ folder:
    PYTHONPATH=src python scripts/seed_demo.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from qualix.db import Project  # noqa: E402
from qualix.services import (  # noqa: E402
    cases, coding, framework, items, memos, relations, reports, sets, sources,
)


def main() -> None:
    pth = os.path.join(os.getcwd(), "demo.qlx")
    for ext in ("", "-wal", "-shm"):
        try:
            os.remove(pth + ext)
        except FileNotFoundError:
            pass
    p = Project.create(pth, "Community Fisheries Study",
                       "Demo project seeded for UI verification")

    files = items.create(p, type="folder", name="Files")
    interviews = items.create(p, type="folder", name="Interviews", parent_id=files["id"])
    texts = {
        "Ken": ("I love fishing on the river. The fishing village depends on the water.\n\n"
                "The community is worried about development and pollution. Fishing is our life."),
        "Wanda": ("The estuary is beautiful but the water quality is poor. I remember fishing "
                  "with my father.\n\nDevelopment brings jobs, but it also threatens the fishing grounds."),
        "Helen": ("Fishing has changed. Young people do not want to fish any more. The village is quiet now.\n\n"
                  "We need clean water and better regulation."),
    }
    srcs = {}
    for name, text in texts.items():
        srcs[name] = sources.add_text(p, name, text, parent_id=interviews["id"])

    codes_root = items.create(p, type="folder", name="Codes")
    env = coding.create_code(p, "Natural environment", parent_id=codes_root["id"])
    fish = coding.create_code(p, "Fishing", parent_id=env["id"])
    dev = coding.create_code(p, "Development", parent_id=codes_root["id"])
    com = coding.create_code(p, "Community", parent_id=codes_root["id"])

    def span(code, src, needle):
        t = srcs[src]["plain_text"]
        i = t.find(needle)
        assert i >= 0, needle
        coding.code_span(p, code["id"], srcs[src]["item_id"], i, len(needle))

    span(env, "Ken", "fishing on the river")
    span(fish, "Ken", "I love fishing")
    span(dev, "Ken", "development and pollution")
    span(com, "Ken", "community")
    span(env, "Wanda", "estuary is beautiful")
    span(fish, "Wanda", "fishing with my father")
    span(dev, "Wanda", "Development brings jobs")
    span(fish, "Helen", "Fishing has changed")
    span(com, "Helen", "village is quiet")
    span(env, "Helen", "clean water")

    cls = cases.create_classification(p, "Participant", kind="case")
    age = cases.create_attribute(p, cls["id"], "Age Group")
    role = cases.create_attribute(p, cls["id"], "Role")
    for nm, av, rv in [("Ken", "50-59", "Fisher"), ("Wanda", "40-49", "Resident"),
                       ("Helen", "60-69", "Fisher")]:
        c = cases.create_case(p, nm)
        cases.set_value(p, age["id"], c["id"], av)
        cases.set_value(p, role["id"], c["id"], rv)

    memo = memos.create(p, "Project protocol",
                        "Remember to keep coding decisions consistent across interviews.")
    memos.create(p, "Reflection on Ken", "Ken frames fishing as identity.")
    relations.link_memo(p, memo["item_id"], srcs["Ken"]["item_id"])
    sets.create_static(p, "Coded interviews",
                       members=[srcs["Ken"]["item_id"], srcs["Wanda"]["item_id"]])

    fw = framework.create(p, "Livelihoods framework",
                          row_ids=[srcs[k]["item_id"] for k in texts],
                          column_ids=[env["id"], fish["id"], dev["id"], com["id"]])
    framework.set_summary(p, fw["item_id"], srcs["Ken"]["item_id"], fish["id"],
                          "Fishing is central to Ken's identity.")
    framework.set_summary(p, fw["item_id"], srcs["Wanda"]["item_id"], dev["id"],
                          "Development seen as a mixed blessing.")

    print("seeded", pth)
    print("summary:", reports.project_summary_data(p)["counts"])
    p.close()


if __name__ == "__main__":
    main()
