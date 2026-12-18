"""Playwright checks: the Visual Builder Launch form preview and published test workflows.

Run on devbox: /opt/wfe/pw/bin/python ui-tests/builder_preview_create_new_pw.py
Needs the workflows "contact-create-new" and "tag-create-new", published, with
extras.contact and extras.tag in show_add_new_item.
"""

import os
import sys

from playwright.sync_api import sync_playwright

B = os.environ.get("NWE_BASE", "http://localhost:8090")
P = B + "/plugins/workflow-engine"
creds = dict(line.strip().split("=", 1) for line in open("/opt/wfe/issues2/src/development/creds.env") if "=" in line)
results = []
HIDE_TOOLBAR = (
    "document.addEventListener('DOMContentLoaded',()=>{const s=document.createElement('style');"
    "s.textContent='#djDebug,#djDebugRoot,#djDebugToolbarHandle{display:none!important;pointer-events:none!important}';"
    "document.head.appendChild(s);});"
)


def check(name, ok, detail=""):
    """Record and print one check."""
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f" :: {detail}" if detail else ""))


def rows(pv):
    """Map each preview field to whether its row is hidden."""
    return dict(
        pv.locator("[data-field]").evaluate_all(
            "els=>els.map(e=>[e.dataset.field, e.closest('.nwe-prev-field').hidden])"
        )
    )


def options(pv, field):
    """Option labels listed in a preview picker."""
    return pv.locator(f"[data-field={field}] [role=option] .nwe-combo-title").all_inner_texts()


def open_picker(pg, pv, field):
    """Open a preview picker and wait for its options."""
    pv.locator(f"[data-field={field}] .nwe-combo").click()
    pg.wait_for_timeout(800)


def pick(pg, pv, field, label):
    """Choose one option in a preview picker."""
    open_picker(pg, pv, field)
    pv.locator(f"[data-field={field}] [role=option]", has_text=label).first.click()
    pg.wait_for_timeout(600)


with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={"width": 1600, "height": 1000})
    ctx.add_init_script(HIDE_TOOLBAR)
    pg = ctx.new_page()
    errors = []
    pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    pg.on("response", lambda r: errors.append(f"{r.status} {r.url}") if r.status >= 400 else None)
    pg.goto(B + "/login/")
    pg.fill("input[name=username]", creds["NAUTOBOT_SUPERUSER_NAME"])
    pg.fill("input[name=password]", creds["NAUTOBOT_SUPERUSER_PASSWORD"])
    pg.click("button[type=submit]")
    pg.wait_for_load_state("networkidle")

    pg.goto(P + "/workflows_list/")
    pg.wait_for_load_state("networkidle")
    for name in ("Contact point of contact", "Tag point of contact"):
        row = pg.locator("tr", has_text=name).first
        text = row.inner_text() if row.count() else ""
        check(
            f"{name} is Published in the workflow list",
            "Published" in text and "Draft" not in text,
            text.replace("\n", " / "),
        )

    for key, field, multi, child_a, child_b, create, existing in (
        ("contact-create-new", "poc_exists", "contacts", "poc_name", "poc_email", "Create New Contact", "Alex Rivera"),
        ("tag-create-new", "tag_exists", "tags", "poc_name", "poc_email", "Create New Tag", "lab-alex"),
    ):
        pg.goto(f"{P}/workflows/{key}/launch/")
        pg.wait_for_load_state("networkidle")
        check(
            f"{key}: Launch page shows the runnable form",
            pg.locator("button.nwe-run[type=submit]").count() == 1,
            pg.url,
        )
        open_picker(pg, pg, field)
        check(f"{key}: Launch picker offers {create}", options(pg, field)[:1] == [create], options(pg, field))
        pg.keyboard.press("Escape")

        pg.goto(f"{P}/workflows/{key}/builder/")
        pg.wait_for_load_state("networkidle")
        pg.wait_for_timeout(1500)
        pv = pg.locator("#studio-preview")
        header = pg.inner_text("#studio-header")
        check(f"{key}: builder shows Published", "Published" in header, header.replace("\n", " / "))

        state = rows(pv)
        check(
            f"{key}: preview hides show_if fields while nothing is chosen",
            state.get(child_a) and state.get(child_b),
            state,
        )

        open_picker(pg, pv, field)
        listed = options(pv, field)
        check(f"{key}: preview picker offers {create} first", listed[:1] == [create], listed)
        pv.locator(f"[data-field={field}] .nwe-picker-search input").fill("nobody-by-this-name")
        pg.wait_for_timeout(600)
        listed = options(pv, field)
        check(f"{key}: preview keeps {create} when the search matches nothing", listed == [create], listed)
        pg.keyboard.press("Escape")

        pick(pg, pv, field, create)
        state = rows(pv)
        combo = pv.locator(f"[data-field={field}] .nwe-combo").inner_text().strip()
        check(f"{key}: preview shows the {create} label", create in combo, combo)
        check(
            f"{key}: preview shows show_if fields after {create}",
            not state.get(child_a) and not state.get(child_b),
            state,
        )

        pick(pg, pv, field, existing)
        state = rows(pv)
        check(
            f"{key}: preview hides show_if fields again for an existing object",
            state.get(child_a) and state.get(child_b),
            state,
        )

        pick(pg, pv, field, create)
        pick(pg, pv, field, existing)
        state = rows(pv)
        check(
            f"{key}: switching back to an existing object hides them", state.get(child_a) and state.get(child_b), state
        )

        open_picker(pg, pv, multi)
        listed = options(pv, multi)
        check(f"{key}: preview multi-object picker has no {create}", create not in listed, listed)
        pg.keyboard.press("Escape")

    check("no console errors or HTTP >= 400", not errors, errors[:5])
    browser.close()

print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
