// Adds the phone's location to a check-in form just before it is sent.
document.querySelectorAll("form[data-locate]").forEach((form) => {
  form.addEventListener("submit", (event) => {
    if (form.dataset.located) return;
    event.preventDefault();
    const button = form.querySelector("button");
    button.disabled = true;
    button.textContent = "Checking location…";
    const send = (position) => {
      if (position) {
        for (const name of ["latitude", "longitude", "accuracy"]) {
          form.elements[name].value = position.coords[name];
        }
      }
      form.dataset.located = "1";
      form.submit();
    };
    if (!navigator.geolocation) return send(null);
    navigator.geolocation.getCurrentPosition(send, () => send(null), {
      enableHighAccuracy: true,
      timeout: 15000,
      maximumAge: 0,
    });
  });
});
