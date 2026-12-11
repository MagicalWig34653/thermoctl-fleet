"use strict";

const confirmation = document.querySelector("[data-account-confirm]");
if (confirmation) {
    confirmation.close();
    confirmation.showModal();
    confirmation.addEventListener("cancel", function (event) {
        event.preventDefault();
        window.location.assign("/ui/account#sicherheit");
    });
}

const feedback = document.querySelector("[data-account-feedback]");
if (feedback && (confirmation || feedback.getAttribute("role") === "alert")) {
    feedback.focus({preventScroll: true});
    if (!confirmation) {
        feedback.scrollIntoView({block: "center"});
    }
}
