"""Playwright checks: "Create New Tag" on the Launch picker (show_add_new_item).

Run on devbox: /opt/wfe/pw/bin/python ui-tests/create_new_picker_pw.py
Needs the seeded workflow "tag-create-new" and extras.tag in show_add_new_item.
"""

import json
import os
import re
import sys

from playwright.sync_api import sync_playwright

B = os.environ.get("NWE_BASE", "http://localhost:8090")
P = B + "/plugins/workflow-engine"
KEY = "tag-create-new"
LAUNCH = f"{P}/workflows/{KEY}/launch/"
creds = dict(line.strip().split("=", 1) for line in open("/opt/wfe/issues2/src/development/creds.env") if "=" in line)
results = []


def check(name, ok, detail=""):
    """Record and print one check."""
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f" :: {detail}" if detail else ""))


def options(pg, field):
    """Return the option labels currently listed in a picker."""
    return pg.locator(f"[data-field={field}] [role=option] .nwe-combo-title").all_inner_texts()


def open_picker(pg, field):
    """Open a picker and wait for its options."""
    pg.click(f"[data-field={field}] .nwe-combo")
    pg.wait_for_selector(f"[data-field={field}] [role=option]", timeout=10000)
    pg.wait_for_timeout(400)


posted = []


def submitted(key):
    """Value of ``key`` in the last launch-form POST (hidden inputs exist only while posting)."""
    from urllib.parse import parse_qs

    if not posted:
        return None
    return (parse_qs(posted[-1], keep_blank_values=True).get(key) or [None])[0]


with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    errors = []
    pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    pg.on("request", lambda q: posted.append(q.post_data or "") if q.method == "POST" and "/launch/" in q.url else None)
    pg.on("response", lambda r: errors.append(f"{r.status} {r.url}") if r.status >= 400 else None)
    pg.goto(B + "/login/")
    pg.fill("input[name=username]", creds["NAUTOBOT_SUPERUSER_NAME"])
    pg.fill("input[name=password]", creds["NAUTOBOT_SUPERUSER_PASSWORD"])
    pg.click("button[type=submit]")
    pg.wait_for_load_state("networkidle")

    pg.goto(LAUNCH)
    pg.wait_for_load_state("networkidle")
    open_picker(pg, "tag_exists")
    rows = options(pg, "tag_exists")
    check("Create New Tag is first in the Launch picker", rows[:1] == ["Create New Tag"], rows)

    pg.fill("[data-field=tag_exists] .nwe-picker-search input", "nobody-by-this-name")
    pg.wait_for_timeout(1200)
    rows = options(pg, "tag_exists")
    check("Create New Tag stays listed when the search matches nothing", rows == ["Create New Tag"], rows)
    check("dependent fields hidden before choosing", pg.locator("[data-field=poc_name]").is_hidden())

    pg.locator("[data-field=tag_exists] [role=option]", has_text="Create New Tag").first.click()
    pg.wait_for_timeout(500)
    combo = pg.locator("[data-field=tag_exists] .nwe-combo").inner_text().strip()
    check("selecting it shows the Create New Tag label", "Create New Tag" in combo, combo)
    check("show_if reveals New tag name", pg.locator("[data-field=poc_name]").is_visible())
    check("show_if reveals New tag email", pg.locator("[data-field=poc_email]").is_visible())

    # Server-side search path (lists over 200 rows) via the options endpoint.
    for term, label in [("Alex", "with matches"), ("nobody-by-this-name", "with 0 matches")]:
        data = pg.request.get(f"{P}/workflows/{KEY}/inputs/tag_exists/options/?search={term}").json()
        first = (data.get("options") or [{}])[0]
        if data.get("error"):
            # This stack cannot call its own REST API from inside the container (port mapping),
            # so the server-side search path is covered by the Django tests instead.
            print(f"SKIP options API search {label}: {data.get('error')}")
            continue
        check(
            f"options API search {label} starts with Create New Tag",
            first.get("value") == "__create__",
            data.get("options"),
        )
    data = pg.request.get(f"{P}/workflows/{KEY}/inputs/tags/options/").json()
    check(
        "multi-object picker does not offer __create__",
        all(o["value"] != "__create__" for o in data.get("options", [])),
        data.get("options"),
    )

    open_picker(pg, "tags")
    rows = options(pg, "tags")
    check("multi-object picker list has no Create New Tag", "Create New Tag" not in rows, rows)
    pg.keyboard.press("Escape")

    pg.fill("[data-field=poc_name] input", "Taylor Morgan")
    pg.fill("[data-field=poc_email] input", "taylor@example.com")
    with pg.expect_navigation(timeout=20000):
        pg.click("button.nwe-run[type=submit]")
    pg.wait_for_load_state("networkidle")
    body = pg.inner_text("body")
    check("posted value is __create__", submitted("tag_exists") == "__create__", submitted("tag_exists"))
    check("submit with __create__ is accepted", "/launch/" not in pg.url and "is required" not in body, pg.url)
    run_url = pg.url
    run_pk = run_url.rstrip("/").split("/")[-1]

    # Run Again (?from_run=)
    pg.goto(f"{LAUNCH}?from_run={run_pk}")
    pg.wait_for_load_state("networkidle")
    pg.wait_for_timeout(1500)
    combo = pg.locator("[data-field=tag_exists] .nwe-combo").inner_text().strip()
    check("Run Again shows the Create New Tag label", "Create New Tag" in combo, combo)
    check("Run Again keeps show_if fields visible", pg.locator("[data-field=poc_name]").is_visible())
    check("Run Again keeps the new contact name", pg.input_value("[data-field=poc_name] input") == "Taylor Morgan")
    check("Run Again posts __create__", submitted("tag_exists") == "__create__", submitted("tag_exists"))

    # Validation re-render: post the launch form directly with "__create__" and no new-tag name,
    # which the server rejects (the browser's own checks would stop an empty required field first).
    pg.goto(LAUNCH)
    pg.wait_for_load_state("networkidle")
    token = pg.locator("input[name=csrfmiddlewaretoken]").first.get_attribute("value")
    response = pg.request.post(
        LAUNCH,
        form={"csrfmiddlewaretoken": token, "tag_exists": "__create__", "poc_name": "", "execution": "immediate"},
        headers={"Referer": LAUNCH},
    )
    html = response.text()
    match = re.search(r'<script id="nwe-launch-config" type="application/json">(.*?)</script>', html, re.S)
    fields = {f["key"]: f for f in json.loads(match.group(1))["fields"]} if match else {}
    tag = fields.get("tag_exists", {})
    check(
        "validation re-render re-shows the launch form", match is not None and response.status == 200, response.status
    )
    check("validation re-render keeps __create__", tag.get("value") == "__create__", tag.get("value"))
    check(
        "validation re-render keeps the Create New Tag label",
        {"value": "__create__", "label": "Create New Tag", "meta": ""} in (tag.get("labels") or []),
        tag.get("labels"),
    )
    holder = ctx.new_page()
    holder.route("**/launch/", lambda route: route.fulfill(status=200, content_type="text/html", body=html))
    holder.goto(LAUNCH)
    holder.wait_for_load_state("networkidle")
    holder.wait_for_timeout(1200)
    combo = holder.locator("[data-field=tag_exists] .nwe-combo").inner_text().strip()
    check("validation re-render draws the Create New Tag label", "Create New Tag" in combo, combo)
    check("validation re-render keeps show_if fields visible", holder.locator("[data-field=poc_name]").is_visible())
    holder.close()

    check("no console errors or HTTP >= 400", not errors, errors[:5])
    browser.close()

print(f"{sum(results)}/{len(results)} passed; run {run_pk}")
sys.exit(0 if all(results) else 1)
