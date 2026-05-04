(function () {
  const MODE_DEFAULTS = {
    OTTO: { ch4: "3.1", n2o: "0.0001" },
    DIESEL: { ch4: "0.2", n2o: "0.0001" },
  };

  function getInlineRow(element) {
    return element.closest("tr") || element.closest(".inline-related");
  }

  function getRowField(row, suffix) {
    return (
      row.querySelector(`select[name$="${suffix}"]`) ||
      row.querySelector(`input[name$="${suffix}"]`) ||
      row.querySelector(`select[id$="${suffix}"]`) ||
      row.querySelector(`input[id$="${suffix}"]`)
    );
  }

  function applyModeDefaults(modeSelect) {
    const row = getInlineRow(modeSelect);
    if (!row) return;

    const ch4Input = getRowField(row, "-ch4_slip_pct");
    const n2oInput = getRowField(row, "-n2o_factor");
    if (!ch4Input || !n2oInput) return;

    const mode = (modeSelect.value || "").toUpperCase();
    const defaults = MODE_DEFAULTS[mode];

    if (!defaults) {
      return;
    }

    ch4Input.value = defaults.ch4;
    n2oInput.value = defaults.n2o;
  }

  function handleChange(event) {
    const target = event.target;
    if (!target || !target.matches('select[name$="-lng_engine_mode"]')) return;
    applyModeDefaults(target);
  }

  function initExistingRows() {
    document
      .querySelectorAll('select[name$="-lng_engine_mode"]')
      .forEach(function (select) {
        if (select.value === "OTTO" || select.value === "DIESEL") {
          applyModeDefaults(select);
        }
      });
  }

  document.addEventListener("change", handleChange);

  document.addEventListener("formset:added", function (event) {
    const row = event.target;
    if (!row) return;
    const modeSelect = getRowField(row, "-lng_engine_mode");
    if (modeSelect) {
      applyModeDefaults(modeSelect);
    }
  });

  window.addEventListener("load", initExistingRows);
})();
