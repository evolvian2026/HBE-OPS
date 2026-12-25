// Viva marks entry. Every save goes to the phone's storage first and is then sent,
// so marks survive a lost connection, a closed tab or an expired login.
(() => {
  const data = JSON.parse(document.getElementById("viva-data").textContent);
  const $ = (id) => document.getElementById(id);
  const students = new Map(data.students.map((s) => [s.id, s]));
  let drafts = {};
  let current = null;
  let sending = false;
  let trouble = "";

  try {
    drafts = JSON.parse(localStorage.getItem(data.key)) || {};
  } catch (error) {
    drafts = {};
  }
  for (const id of Object.keys(drafts)) if (!students.has(Number(id))) delete drafts[id];

  function store() {
    try {
      if (Object.keys(drafts).length) localStorage.setItem(data.key, JSON.stringify(drafts));
      else localStorage.removeItem(data.key);
      return true;
    } catch (error) {
      return false;
    }
  }

  // --- Sending ---

  async function send() {
    if (sending) return;
    sending = true;
    trouble = "";
    for (const [id, draft] of Object.entries(drafts)) {
      if (draft.error || draft.conflict) continue;
      render();
      let response;
      try {
        response = await fetch(data.url, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": $("entry").elements.csrfmiddlewaretoken.value,
          },
          body: JSON.stringify({ id: Number(id), ...draft }),
        });
      } catch (error) {
        trouble = "No internet. Marks are kept on this phone and will be sent when it returns.";
        break;
      }
      const isJson = (response.headers.get("Content-Type") || "").includes("json");
      if (!isJson) {
        trouble = response.status >= 500
          ? "The server has a problem. Marks are kept on this phone and will be sent again."
          : "Marks are kept on this phone. Reload this page and log in again to send them.";
        break;
      }
      const body = await response.json();
      const latest = drafts[id]; // may have been edited again while sending
      const edited = !latest || latest.stamp !== draft.stamp;
      if (response.ok) {
        Object.assign(students.get(Number(id)), body.saved, { problem: "" });
        if (edited && latest) latest.version = body.saved.version;
        else delete drafts[id];
      } else if (response.status === 409) {
        Object.assign(students.get(Number(id)), body.saved);
        if (latest) latest.conflict = true;
      } else if (!edited) {
        latest.error = body.error;
      }
      store();
    }
    sending = false;
    render();
    const more = Object.values(drafts).some((d) => !d.error && !d.conflict);
    if (more && !trouble) send();
  }

  // --- Showing ---

  const view = (student) => {
    const draft = drafts[student.id];
    if (!draft) return student;
    return { ...student, ...draft, status: draft.absent ? "absent" : "marked", total: sum(draft.scores) };
  };
  const sum = (scores) => String(Object.values(scores).reduce((a, b) => a + (Number(b) || 0), 0));
  const make = (tag, text, className) => {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  };

  function render() {
    const query = $("find").value.trim().toLowerCase();
    const list = $("students");
    list.replaceChildren();
    let pending = 0;
    for (const student of students.values()) {
      const shown = view(student);
      const draft = drafts[student.id];
      if (shown.status === "pending") pending += 1;
      if (query && !`${student.roll} ${student.name}`.toLowerCase().includes(query)) continue;
      const button = make("button", "", "pick");
      button.type = "button";
      const label = make("span", student.name);
      label.append(make("small", student.roll));
      let state = ["Not marked", "tag"];
      if (draft && draft.conflict) state = ["Changed on another device", "tag bad"];
      else if (draft && draft.error) state = ["Not accepted", "tag bad"];
      else if (draft) state = ["On this phone", "tag"];
      else if (student.problem) state = ["Fix this", "tag bad"];
      else if (shown.status === "absent") state = ["Absent", "tag good"];
      else if (shown.status === "marked") state = [Number(shown.total).toString(), "tag good"];
      button.append(label, make("span", ...state));
      button.addEventListener("click", () => open(student.id));
      const item = document.createElement("li");
      item.append(button);
      list.append(item);
    }
    const waiting = Object.keys(drafts).length;
    const stuck = Object.values(drafts).filter((d) => d.error || d.conflict).length;
    const sync = $("sync");
    sync.className = "notice " + (trouble || stuck ? "warning" : waiting ? "" : "success");
    sync.textContent = trouble
      || (stuck ? `${stuck} need your attention. Open the students marked in red.`
        : waiting ? `Sending ${waiting}…` : "All marks entered so far are saved.");
    $("submit").disabled = Boolean(pending || waiting);
    $("left").textContent = pending ? `${pending} students still to mark.`
      : waiting ? "Some marks have not been sent yet."
        : "All students are done. You cannot edit the marks after submitting.";
  }

  function updateTotal() {
    const absent = $("absent").checked;
    const inputs = [...$("fields").querySelectorAll("input")];
    for (const input of inputs) input.disabled = absent;
    const max = data.criteria.reduce((a, c) => a + c.max, 0);
    const total = inputs.reduce((a, i) => a + (Number(i.value) || 0), 0);
    $("total").textContent = absent ? "Absent" : `${total} of ${max}`;
  }

  function showNote(text) {
    $("note").textContent = text;
    $("note").hidden = !text;
  }

  function open(id) {
    current = id;
    const student = students.get(id);
    const shown = view(student);
    const draft = drafts[id];
    $("who").textContent = `${student.name}, ${student.roll}`;
    $("fields").replaceChildren(...data.criteria.map((c) => {
      const box = make("div", "", "field");
      const label = make("label", `${c.name} (out of ${c.max})`);
      label.htmlFor = `c${c.id}`;
      const input = document.createElement("input");
      Object.assign(input, { id: `c${c.id}`, type: "text", inputMode: "decimal", autocomplete: "off" });
      input.value = shown.scores[c.id] ?? "";
      input.addEventListener("input", updateTotal);
      box.append(label, input);
      return box;
    }));
    $("absent").checked = shown.status === "absent";
    $("remarks").value = shown.remarks || "";
    let note = student.problem;
    if (draft && draft.error) note = draft.error;
    if (draft && draft.conflict) {
      const other = student.status === "absent" ? "absent" : `a total of ${Number(student.total)}`;
      note = `Another device saved ${other} for this student. Check the marks below and save to replace it.`;
    }
    showNote(note || "");
    updateTotal();
    $("entry").hidden = false;
    $("entry").scrollIntoView({ block: "start" });
  }

  function readForm() {
    const absent = $("absent").checked;
    const scores = {};
    if (!absent) {
      for (const c of data.criteria) {
        const text = $(`c${c.id}`).value.trim();
        const marks = Number(text);
        if (!text) throw new Error(`Enter marks for ${c.name}.`);
        if (!/^\d+(\.\d+)?$/.test(text) || marks > c.max) throw new Error(`${c.name} must be from 0 to ${c.max}.`);
        if ((marks * 2) % 1) throw new Error(`${c.name}: use whole or half marks.`);
        scores[c.id] = text;
      }
    }
    return { absent, scores, remarks: $("remarks").value.trim() };
  }

  $("entry").addEventListener("submit", (event) => {
    event.preventDefault();
    let entry;
    try {
      entry = readForm();
    } catch (error) {
      showNote(error.message);
      return;
    }
    const id = current;
    drafts[id] = { ...entry, version: students.get(id).version, stamp: `${Date.now()}-${Math.random()}` };
    if (!store()) {
      showNote("This phone's storage is full or blocked. Keep this page open until the marks are sent.");
    }
    const order = [...students.keys()];
    const after = order.slice(order.indexOf(id) + 1).concat(order);
    const next = after.find((other) => view(students.get(other)).status === "pending");
    if (next === undefined) $("entry").hidden = true;
    else open(next);
    render();
    send();
  });
  $("absent").addEventListener("change", updateTotal);
  $("close").addEventListener("click", () => { $("entry").hidden = true; });
  $("find").addEventListener("input", render);
  window.addEventListener("online", send);
  setInterval(() => { if (Object.keys(drafts).length) send(); }, 15000);
  render();
  send();
})();
