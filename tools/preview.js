// Keeps the preview harmless: forms and removed links only show a message.
(() => {
  const tell = () => {
    let box = document.getElementById("preview-note");
    if (!box) {
      box = document.createElement("p");
      box.id = "preview-note";
      box.setAttribute("role", "status");
      document.body.append(box);
    }
    box.textContent = "This is a preview, so this button does nothing here. It works in the real app.";
    clearTimeout(box.timer);
    box.timer = setTimeout(() => box.remove(), 4000);
  };
  document.addEventListener("submit", (event) => {
    if (event.target.id === "entry") return; // the marks page works inside the browser
    event.preventDefault();
    event.stopImmediatePropagation();
    tell();
  }, true);
  document.addEventListener("click", (event) => {
    if (event.target.closest("[data-preview-off]")) {
      event.preventDefault();
      tell();
    }
  }, true);
  // Stand in for the server on the marks page: accept the marks and forget them.
  window.fetch = async (url, options) => {
    const sent = JSON.parse(options.body);
    const total = Object.values(sent.scores).reduce((a, b) => a + Number(b), 0);
    const saved = {
      id: sent.id, status: sent.absent ? "absent" : "marked", scores: sent.scores,
      remarks: sent.remarks, version: sent.version + 1, total: sent.absent ? null : String(total),
    };
    return new Response(JSON.stringify({ saved }), { headers: { "Content-Type": "application/json" } });
  };
})();
