(() => {
    const dashboard = document.getElementById("ac-dashboard");
    if (!dashboard) return;
    let hiddenAt = 0;
    let requesting = false;
    document.addEventListener("visibilitychange", async () => {
        if (document.hidden) {
            hiddenAt = Date.now();
            return;
        }
        if (!hiddenAt || Date.now() - hiddenAt < 15000 || requesting) return;
        hiddenAt = 0;
        requesting = true;
        try {
            const response = await fetch(location.href, {cache: "no-store", credentials: "same-origin"});
            if (!response.ok || response.redirected) {
                dashboard.querySelector("[data-refresh-status]").textContent = "Refresh progress to check the current assessment.";
                return;
            }
            const next = new DOMParser().parseFromString(await response.text(), "text/html").getElementById("ac-dashboard");
            if (next && !dashboard.contains(document.activeElement)) {
                dashboard.replaceChildren(...next.children);
                dashboard.querySelector("[data-refresh-status]").textContent = "Progress refreshed.";
            }
        } catch {
            dashboard.querySelector("[data-refresh-status]").textContent = "Progress could not be refreshed.";
        } finally {
            requesting = false;
        }
    });
})();
