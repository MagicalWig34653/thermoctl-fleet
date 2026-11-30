// Keeps the initial colour scheme consistent before styles or modules load.
(function () {
    try {
        const theme = localStorage.getItem("fleet-theme");
        if (theme === "light" || theme === "dark") {
            document.documentElement.dataset.theme = theme;
        }
    } catch {
        // Private or sandboxed storage can be unavailable. CSS follows the system.
    }
})();
