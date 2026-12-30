(() => {
    const form = document.querySelector("#ac-key");
    if (!form) return;
    const count = Number(form.dataset.count);
    const output = form.querySelector("#paper-key");
    const editor = form.querySelector("[data-key-editor]");
    const questions = Array.from(editor.querySelectorAll("[data-question]"));
    const save = form.querySelector("[data-key-save]");
    const paste = form.querySelector("#key-paste");
    const feedback = form.querySelector("[data-key-feedback]");
    const list = form.querySelector("[data-key-preview-list]");
    const apply = form.querySelector("[data-key-apply]");
    let preview = "";
    let dirty = false;

    const normalized = value => value.toUpperCase().replace(/\s/g, "");
    const answer = question => question.querySelector(":checked")?.value || "";

    function update() {
        const answers = questions.map(answer);
        const filled = answers.filter(Boolean).length;
        output.value = answers.join("");
        save.disabled = filled !== count;
        editor.querySelector("[data-key-count]").textContent = `${filled} / ${count} answers entered`;
        editor.querySelector("[data-key-progress]").value = filled;
        for (const block of editor.querySelectorAll(".ac-key-block")) {
            const rows = Array.from(block.querySelectorAll("[data-question]"));
            block.querySelector("[data-key-block-count]").textContent =
                `${rows.filter(answer).length} / ${rows.length} answered`;
        }
    }

    function assign(value) {
        questions.forEach((question, index) => {
            for (const option of question.querySelectorAll("input")) option.checked = option.value === value[index];
        });
        update();
    }

    function clearPreview() {
        preview = "";
        list.replaceChildren();
        list.hidden = true;
        apply.disabled = true;
        feedback.classList.remove("text-danger", "text-success");
        feedback.textContent = "";
    }

    paste.addEventListener("input", clearPreview);
    editor.querySelector("[data-key-preview]").addEventListener("click", () => {
        clearPreview();
        const letters = normalized(paste.value);
        const invalid = [...letters].findIndex(letter => !"ABCD".includes(letter));
        if (invalid >= 0 || letters.length !== count) {
            feedback.classList.add("text-danger");
            feedback.textContent = invalid >= 0 ? `Answer ${invalid + 1} must be A, B, C or D.`
                : `Enter exactly ${count} answers. The sequence has ${letters.length}.`;
            return;
        }
        preview = letters;
        for (const letter of preview) {
            const item = document.createElement("li");
            item.textContent = letter;
            list.append(item);
        }
        list.hidden = false;
        feedback.textContent = `${count} valid answers. Applying this sequence replaces current entries.`;
        apply.disabled = false;
    });
    apply.addEventListener("click", () => {
        if (!preview) return;
        assign(preview);
        dirty = true;
        clearPreview();
        feedback.classList.add("text-success");
        feedback.textContent = "Answers applied.";
    });
    editor.addEventListener("change", event => {
        if (event.target.matches("input[type=radio]")) {
            dirty = true;
            update();
        }
    });
    form.addEventListener("submit", () => { dirty = false; });
    window.addEventListener("beforeunload", event => {
        if (dirty) {
            event.preventDefault();
            event.returnValue = "";
        }
    });
    const initial = normalized(output.value);
    if (initial.length <= count && /^[ABCD]*$/.test(initial)) assign(initial);
    else update();
    output.required = false;
    form.querySelector("[data-key-fallback]").hidden = true;
    editor.hidden = false;
})();
