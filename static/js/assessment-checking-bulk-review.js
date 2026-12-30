(() => {
    const form = document.getElementById("ac-bulk-review");
    if (!form) return;
    const boxes = Array.from(form.querySelectorAll('input[name="selected"]'));
    const selectAll = document.getElementById("ac-select-eligible");
    const clear = document.getElementById("ac-clear-selection");
    const verify = document.getElementById("ac-verify-selected");
    const panel = document.getElementById("ac-confirm-review");
    const count = document.getElementById("ac-selection-count");
    const confirmationCount = document.getElementById("ac-confirm-count");
    const declaration = form.querySelector('[name="verified"]');
    const selectedResults = document.getElementById("ac-selected-results");

    function updateCount() {
        const selected = boxes.filter(box => box.checked).length;
        count.textContent = `${selected} selected`;
        confirmationCount.textContent = `${selected} selected · ${boxes.length - selected} eligible results not selected`;
        verify.disabled = clear.disabled = selected === 0;
        selectAll.disabled = selected === boxes.length;
    }

    function selectionChanged() {
        declaration.checked = false;
        updateCount();
    }

    function select(checked) {
        boxes.forEach(box => { box.checked = checked; });
        selectionChanged();
    }

    for (const button of form.querySelectorAll("[data-evidence-toggle]")) {
        const details = document.getElementById(button.getAttribute("aria-controls"));
        button.hidden = false;
        button.addEventListener("click", () => {
            details.hidden = !details.hidden;
            button.setAttribute("aria-expanded", String(!details.hidden));
        });
    }
    selectAll.hidden = clear.hidden = verify.hidden = false;
    selectAll.addEventListener("click", () => select(true));
    clear.addEventListener("click", () => select(false));
    verify.addEventListener("click", () => {
        panel.open = true;
        panel.querySelector("textarea").focus();
    });
    form.addEventListener("change", event => {
        if (boxes.includes(event.target)) selectionChanged();
    });
    form.addEventListener("invalid", () => { panel.open = true; }, true);
    form.addEventListener("submit", event => {
        const selected = boxes.filter(box => box.checked);
        if (!selected.length) {
            event.preventDefault();
            count.textContent = confirmationCount.textContent = "Select at least one checked result.";
            boxes[0].focus();
            return;
        }
        selectedResults.value = JSON.stringify(selected.map(box => box.value));
        boxes.forEach(box => { box.removeAttribute("name"); });
    });
    window.addEventListener("pageshow", event => {
        if (event.persisted) {
            boxes.forEach(box => { box.name = "selected"; });
            selectedResults.value = "";
            declaration.checked = false;
        }
        updateCount();
    });
    updateCount();
})();
