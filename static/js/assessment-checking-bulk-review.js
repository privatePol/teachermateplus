(() => {
    const form = document.getElementById("ac-bulk-review");
    const boxes = Array.from(form.querySelectorAll('input[name="selected"]'));
    const selectAll = document.getElementById("ac-select-eligible");
    const clear = document.getElementById("ac-clear-selection");
    const count = document.getElementById("ac-selection-count");
    const confirmationCount = document.getElementById("ac-confirm-count");
    const selectedResults = document.getElementById("ac-selected-results");

    function updateCount() {
        count.textContent = confirmationCount.textContent = `${boxes.filter(box => box.checked).length} selected`;
    }

    function select(checked) {
        boxes.forEach(box => { box.checked = checked; });
        updateCount();
    }

    selectAll.hidden = clear.hidden = false;
    selectAll.addEventListener("click", () => select(true));
    clear.addEventListener("click", () => select(false));
    form.addEventListener("change", updateCount);
    form.addEventListener("submit", event => {
        const selected = boxes.filter(box => box.checked);
        if (!selected.length) {
            event.preventDefault();
            count.textContent = confirmationCount.textContent = "Select at least one checked result.";
            boxes[0].focus();
            return;
        }

        // Pack large selections into one field to keep the number of submitted fields bounded.
        selectedResults.value = JSON.stringify(selected.map(box => box.value));
        boxes.forEach(box => { box.removeAttribute("name"); });
    });
    window.addEventListener("pageshow", updateCount);
    updateCount();
})();
