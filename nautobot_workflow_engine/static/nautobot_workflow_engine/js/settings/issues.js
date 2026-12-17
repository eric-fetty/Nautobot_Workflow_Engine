// Settings page: the Issues & Feedback card shows only its on/off switch until it is turned on,
// and the email settings only while "Send email notifications" is on too.
const issuesForm = document.querySelector("form.nwe-settings");
const issuesToggle = issuesForm && issuesForm.querySelector('input[name="issues_enabled"]');
const emailToggle = issuesForm && issuesForm.querySelector('input[name="issues_email_enabled"]');

const rowsFor = (names) =>
    names.map((name) => document.getElementById(`id_${name}-container`)).filter((row) => row !== null);

if (issuesForm && issuesToggle) {
    const rows = rowsFor(["issues_allow_feature_requests", "issues_log_excerpt_lines", "issues_user_reports_per_hour", "issues_auto_report_enabled", "issues_auto_report_statuses", "issues_email_enabled"]);
    const extra = document.getElementById("nwe-issues-extra");
    if (extra) rows.push(extra);
    const emailRows = rowsFor(["issues_email_channel", "issues_email_detail", "issues_email_link_base", "issues_notify_cooldown_minutes", "issues_max_emails_per_hour"]);
    const emailExtra = document.getElementById("nwe-issues-email-extra");
    if (emailExtra) emailRows.push(emailExtra);
    const showDetails = () => {
        rows.forEach((row) => row.classList.toggle("d-none", !issuesToggle.checked));
        const emailOn = issuesToggle.checked && emailToggle !== null && emailToggle.checked;
        emailRows.forEach((row) => row.classList.toggle("d-none", !emailOn));
    };
    issuesToggle.addEventListener("change", showDetails);
    if (emailToggle) emailToggle.addEventListener("change", showDetails);
    showDetails();
}
