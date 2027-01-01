/* Dashboard charts. Chart.js is vendored in static/nautobot_workflow_engine/vendor (MIT). */

(function () {
    "use strict";

    var dataEl = document.getElementById("nwe-dash-charts");
    if (!dataEl || typeof Chart === "undefined") {
        return;
    }
    var data = JSON.parse(dataEl.textContent);

    function cssVar(name, fallback) {
        var value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
        return value || fallback;
    }

    function palette() {
        // Label colour is the body text colour, which meets WCAG AA in both themes.
        return {
            text: cssVar("--bs-body-color", "#212529"),
            grid: cssVar("--bs-border-color", "#dee2e6"),
            bar: "#3b82c4",
            success: "#2e9e5b",
            failed: "#d64545",
            canceled: "#7b8794",
            other: "#c9a227",
            line: "#3b82c4",
        };
    }

    var charts = [];

    function scaleOptions(p, stacked) {
        return {
            x: { stacked: !!stacked, grid: { display: false }, ticks: { color: p.text, maxRotation: 0, autoSkip: true } },
            y: { stacked: !!stacked, beginAtZero: true, grid: { color: p.grid }, ticks: { color: p.text, precision: 0 } },
        };
    }

    function build() {
        var p = palette();
        charts.forEach(function (c) {
            c.destroy();
        });
        charts = [];

        var monthly = document.getElementById("timeSavedChart");
        if (monthly) {
            charts.push(
                new Chart(monthly, {
                    type: "bar",
                    data: {
                        labels: data.monthly.map(function (m) { return m.label; }),
                        datasets: [{ label: "Minutes saved", data: data.monthly.map(function (m) { return m.minutes; }), backgroundColor: p.bar }],
                    },
                    options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: scaleOptions(p) },
                })
            );
        }

        var cats = document.getElementById("successByCategoryChart");
        if (cats) {
            var sets = [
                { label: "Success", key: "success", color: p.success },
                { label: "Failed", key: "failed", color: p.failed },
                { label: "Canceled", key: "canceled", color: p.canceled },
                { label: "Other", key: "other", color: p.other },
            ]
                .filter(function (s) {
                    return s.key !== "other" || data.categories.some(function (c) { return c.other > 0; });
                })
                .map(function (s) {
                    return {
                        label: s.label,
                        data: data.categories.map(function (c) { return c[s.key]; }),
                        backgroundColor: s.color,
                    };
                });
            charts.push(
                new Chart(cats, {
                    type: "bar",
                    data: { labels: data.categories.map(function (c) { return c.label; }), datasets: sets },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: { legend: { labels: { color: p.text } } },
                        scales: scaleOptions(p, true),
                    },
                })
            );
        }

        var users = document.getElementById("topUsersChart");
        if (users) {
            var userScales = scaleOptions(p);
            charts.push(
                new Chart(users, {
                    type: "bar",
                    data: {
                        labels: data.users.map(function (u) { return u.label; }),
                        datasets: [{ label: "Runs", data: data.users.map(function (u) { return u.count; }), backgroundColor: p.success }],
                    },
                    options: {
                        indexAxis: "y",
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: { legend: { display: false } },
                        scales: {
                            x: { beginAtZero: true, grid: { color: p.grid }, ticks: { color: p.text, precision: 0 } },
                            y: { grid: { display: false }, ticks: { color: p.text } },
                        },
                    },
                })
            );
            void userScales;
        }

        var usage = document.getElementById("usageOverTimeChart");
        if (usage) {
            charts.push(
                new Chart(usage, {
                    type: "line",
                    data: {
                        labels: data.usage.map(function (b) { return b.label; }),
                        datasets: [{ label: "Runs", data: data.usage.map(function (b) { return b.count; }), borderColor: p.line, backgroundColor: p.line, tension: 0.2 }],
                    },
                    options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: scaleOptions(p) },
                })
            );
        }
    }

    build();

    var themeObserver = new MutationObserver(function () {
        build();
    });
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ["data-bs-theme", "data-theme"] });

    var range = document.getElementById("timeRangeSelect");
    if (range) {
        range.addEventListener("change", function () {
            var custom = range.value === "custom";
            document.querySelectorAll(".custom-range-field").forEach(function (el) {
                el.hidden = !custom;
            });
        });
    }
})();
