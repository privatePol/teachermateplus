(() => {
    const viewer = document.querySelector("[data-scan-viewer]");
    if (viewer) {
        const image = viewer.querySelector("img");
        const slider = viewer.querySelector('input[type="range"]');
        const area = viewer.querySelector("[data-scan-area]");
        const output = viewer.querySelector("output");
        function scale() {
            image.style.width = slider.value + "%";
            output.textContent = slider.value + "%";
        }
        slider.addEventListener("input", scale);
        viewer.querySelector("[data-scan-fit]").addEventListener("click", () => {
            if (image.naturalWidth && image.naturalHeight) {
                const fit = 100 * area.clientHeight * image.naturalWidth / (area.clientWidth * image.naturalHeight);
                slider.value = String(Math.min(100, Math.max(25, Math.floor(fit / 5) * 5)));
            }
            area.scrollTo(0, 0);
            scale();
        });
        viewer.querySelector("[data-scan-reset]").addEventListener("click", () => {
            slider.value = "100";
            area.scrollTo(0, 0);
            scale();
        });
        function finished() {
            viewer.querySelector("[data-scan-loading]").hidden = true;
            viewer.querySelector("[data-scan-error]").hidden = Boolean(image.naturalWidth);
        }
        if (image.complete) finished();
        else {
            image.addEventListener("load", finished, {once: true});
            image.addEventListener("error", finished, {once: true});
        }
    }
    const form = document.getElementById("ac-exception-form");
    if (!form) return;
    let dirty = false;
    form.addEventListener("input", () => { dirty = true; });
    form.addEventListener("submit", () => { dirty = false; });
    window.addEventListener("beforeunload", event => {
        if (dirty) {
            event.preventDefault();
            event.returnValue = "";
        }
    });
})();
