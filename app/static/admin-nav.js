"use strict";
// One admin section at a time, chosen by the URL hash (#users, #ai, #logs, #templates, #updates, #images, #audit).
(() => {
  const panels = [...document.querySelectorAll("section.ap-panel")];
  const links = [...document.querySelectorAll("#ap-nav a")];
  function show() {
    // a section whose menu entry is hidden (Images on an installation without a build machine) is not offered
    const known = links.filter((link) => !link.hidden).map((link) => link.dataset.panel);
    const wanted = location.hash.slice(1);
    const name = known.includes(wanted) ? wanted : known[0];
    panels.forEach((panel) => panel.classList.toggle("ap-active", panel.dataset.panel === name));
    links.forEach((link) => {
      if (link.dataset.panel === name) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
  }

  window.addEventListener("hashchange", show);
  window.showAdminSection = show; // for a section that appears or disappears later (admin-images.js)
  show();
})();
