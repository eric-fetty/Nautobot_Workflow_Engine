// Settings page: the Issues & Feedback card shows only its on/off switch until it is turned on.
const issuesForm = document.querySelector("form.nwe-settings");
const issuesToggle = issuesForm && issuesForm.querySelector('input[name="issues_enabled"]');

if (issuesForm && issuesToggle) {
    const rows = ["issues_allow_feature_requests", "issues_log_excerpt_lines", "issues_user_reports_per_hour", "issues_auto_report_enabled", "issues_auto_report_statuses"]
        .map((name) => document.getElementById(`id_${name}-container`))
        .filter((row) => row !== null);
    const extra = document.getElementById("nwe-issues-extra");
    if (extra) rows.push(extra);
    const showDetails = () => rows.forEach((row) => row.classList.toggle("d-none", !issuesToggle.checked));
    issuesToggle.addEventListener("change", showDetails);
    showDetails();
}
