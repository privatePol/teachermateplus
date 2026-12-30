(() => {
    const form = document.querySelector("#ac-posting");
    if (!form) return;
    const confirm = form.querySelector("[data-confirm-post]");
    const count = form.querySelector("[data-post-count]");
    const next = form.querySelector("[data-continue-post]");
    function update() {
        if (!count) return;
        const selected = form.querySelectorAll('[name="selected"]:checked').length;
        count.textContent = `${selected} selected`;
        next.disabled = selected === 0;
    }
    form.addEventListener("change", update);
    form.addEventListener("submit", event => {
        if (!confirm) return;
        if (confirm.disabled) {
            event.preventDefault();
            return;
        }
        confirm.disabled = true;
        confirm.textContent = "Posting scores…";
    });
    window.addEventListener("pageshow", event => {
        if (confirm && event.persisted) {
            form.querySelector('[name="verified"]').checked = false;
            confirm.disabled = false;
            confirm.textContent = "Confirm and post scores";
        }
        update();
    });
    update();
})();
