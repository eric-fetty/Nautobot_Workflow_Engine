// Settings page: show the run history cleanup options only while it is turned on, and keep the
// "would delete N runs" line in step with the values on the form (nothing is deleted from here).
const form = document.querySelector("form.nwe-settings");
const toggle = form && form.querySelector('input[name="run_retention_enabled"]');
const line = document.getElementById("nwe-retention-preview");

if (form && toggle && line) {
    const detailNames = ["run_retention_age", "run_retention_unit", "run_retention_statuses", "run_retention_keep_latest", "retention_keep_open_issue_runs", "retention_open_issue_hold_days", "retention_issue_delivery_days", "retention_closed_issue_days"];
    const detailInputs = detailNames.flatMap((name) => Array.from(form.querySelectorAll(`[name="${name}"]`)));
    const rows = detailNames
        .map((name) => document.getElementById(`id_${name}-container`))
        .filter((row) => row !== null);
    const extra = document.getElementById("nwe-retention-extra");
    if (extra) rows.push(extra);

    const showDetails = () => {
        rows.forEach((row) => row.classList.toggle("d-none", !toggle.checked));
    };
    toggle.addEventListener("change", showDetails);
    showDetails();

    const previewUrl = line.dataset.url;
    let timer = null;
    const refresh = () => {
        const age = form.querySelector('[name="run_retention_age"]');
        const unit = form.querySelector('[name="run_retention_unit"]');
        const keep = form.querySelector('[name="run_retention_keep_latest"]');
        const params = new URLSearchParams();
        params.set("age", age.value);
        params.set("unit", unit.value);
        params.set("keep_latest", keep.value || "0");
        params.append("statuses", "");
        Array.from(form.querySelector('[name="run_retention_statuses"]').selectedOptions).forEach((option) =>
            params.append("statuses", option.value),
        );
        fetch(`${previewUrl}?${params.toString()}`, { headers: { Accept: "application/json" } })
            .then((response) => (response.ok ? response.json() : Promise.reject(new Error(response.status))))
            .then((data) => {
                line.textContent = data.text;
            })
            .catch(() => {});
    };
    detailInputs.forEach((input) => {
        const queue = () => {
            window.clearTimeout(timer);
            timer = window.setTimeout(refresh, 250);
        };
        input.addEventListener("input", queue);
        input.addEventListener("change", queue);
        // Select2 announces picks through jQuery events only.
        if (window.jQuery) window.jQuery(input).on("change select2:select select2:unselect", queue);
    });
}
