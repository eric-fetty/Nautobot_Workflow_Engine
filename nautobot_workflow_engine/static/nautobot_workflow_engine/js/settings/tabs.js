// Settings page tabs. The open tab is kept in ?tab= so a reload or a save comes back to it
// (Nautobot drops #anchors). The hidden field carries it with the save.
const tabList = document.getElementById("nwe-settings-tabs");
const hidden = document.getElementById("nwe-settings-tab");

const remember = (slug) => {
    if (hidden) hidden.value = slug;
    const url = new URL(window.location.href);
    if (slug === tabList.querySelector("[data-tab]").dataset.tab) url.searchParams.delete("tab");
    else url.searchParams.set("tab", slug);
    window.history.replaceState(window.history.state, "", url);
};

const show = (slug) => {
    const button = tabList && tabList.querySelector('[data-tab="' + slug + '"]');
    if (!button) return;
    if (window.bootstrap && window.bootstrap.Tab) window.bootstrap.Tab.getOrCreateInstance(button).show();
    else button.click();
};

if (tabList) {
    tabList.querySelectorAll('[data-bs-toggle="tab"]').forEach((button) => {
        button.addEventListener("shown.bs.tab", () => remember(button.dataset.tab));
    });
    document.querySelectorAll(".nwe-tab-jump").forEach((link) => {
        link.addEventListener("click", () => {
            show(link.dataset.tab);
            tabList.querySelector('[data-tab="' + link.dataset.tab + '"]').focus();
        });
    });
    // A tab opened by the server (after a save or an error) is written into the address too.
    const active = tabList.querySelector(".nav-link.active");
    if (active) remember(active.dataset.tab);
}
