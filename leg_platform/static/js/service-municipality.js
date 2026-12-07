/* Municipalities of the service area (administration): the list of municipalities shows only those of the chosen
   canton. The list has one group per canton; the server checks the pair. Without this script the full list is shown. */
(() => {
  "use strict";
  const canton = document.getElementById("id_canton");
  const municipality = document.getElementById("id_name");
  if (!canton || !municipality) return;
  const update = () => {
    for (const group of municipality.querySelectorAll("optgroup")) {
      const shown = !canton.value || group.label === canton.value;
      group.hidden = !shown;
      group.disabled = !shown;
    }
    const chosen = municipality.selectedOptions[0];
    if (chosen && chosen.parentElement.disabled) municipality.value = "";
  };
  const follow = () => {
    // A municipality chosen first sets its canton.
    const chosen = municipality.selectedOptions[0];
    if (chosen && chosen.parentElement.tagName === "OPTGROUP" && !canton.value) {
      canton.value = chosen.parentElement.label;
      update();
    }
  };
  canton.addEventListener("change", update);
  municipality.addEventListener("change", follow);
  update();
})();
