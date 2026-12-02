"use strict";

const resetForm = document.getElementById("reset-password");
const resetToken = window.location.hash.slice(1);
if (/^[A-Za-z0-9_-]{43}$/.test(resetToken)) {
    resetForm.elements.token.value = resetToken;
    resetForm.hidden = false;
    document.getElementById("reset-help").hidden = true;
    history.replaceState(null, "", window.location.pathname);
}
