(() => {
  "use strict";

  for (const form of document.querySelectorAll("[data-list-filters]")) {
    const {academic_year_id: year, term_id: term} = form.elements;
    const termOptions = form.querySelector("[data-term-options]").content;
    year.addEventListener("change", () => {
      const selected = term.value;
      term.replaceChildren(new Option("All Terms", ""));
      for (const option of termOptions.querySelectorAll("option")) {
        if (!year.value || option.dataset.year === year.value) {
          const label = year.value ? option.text : `${option.dataset.yearLabel} / ${option.text}`;
          term.add(new Option(label, option.value, false, option.value === selected));
        }
      }
    });

    for (const lookup of form.querySelectorAll("[data-lookup]")) {
      const kind = lookup.dataset.lookup;
      const select = lookup.querySelector("select");
      const input = lookup.querySelector("[data-lookup-search]");
      const status = lookup.querySelector("[data-lookup-status]");
      let request;
      function clearOptions() {
        request?.abort();
        request = undefined;
        select.length = 1;
        status.textContent = "";
      }
      async function findOptions() {
        request?.abort();
        const current = request = new AbortController();
        const params = new URLSearchParams({kind, search: input.value});
        for (const name of ["campus_id", "academic_year_id", "term_id", "course_id", "section_id"]) {
          if (name !== select.name && form.elements[name].value) {
            params.set(name, form.elements[name].value);
          }
        }
        status.textContent = "Searching…";
        try {
          const response = await fetch(`${form.dataset.optionsUrl}?${params}`, {
            cache: "no-store", signal: current.signal,
          });
          if (!response.ok) throw new Error("Lookup unavailable");
          const data = await response.json();
          if (request !== current) return;
          const selected = select.selectedOptions[0];
          select.length = 1;
          if (selected.value && !data.results.some(row => String(row.id) === selected.value)) select.add(selected);
          for (const row of data.results) {
            select.add(new Option(row.label, row.id, false, String(row.id) === selected.value));
          }
          status.textContent = data.more ? "Showing 50 matches. Refine your search for more."
            : data.results.length ? "Select a match from the list." : "No matches found.";
        } catch (_) {
          if (request === current) status.textContent = "Search unavailable. Try again.";
        } finally {
          if (request === current) request = undefined;
        }
      }
      lookup.querySelector("[data-lookup-button]").addEventListener("click", findOptions);
      input.addEventListener("keydown", event => {
        if (event.key === "Enter") {
          event.preventDefault();
          findOptions();
        }
      });
      for (const name of ["campus_id", "academic_year_id", "term_id", "course_id", "section_id"]) {
        if (name !== select.name && (kind === "offering" || name !== "course_id")) {
          form.elements[name].addEventListener("change", clearOptions);
        }
      }
    }
  }
})();
