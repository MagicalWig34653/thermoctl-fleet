// The links and GET forms remain usable if this file is unavailable.
(function () {
    "use strict";
    document.documentElement.classList.add("js");

    document.addEventListener("DOMContentLoaded", function () {
        const sidebar = document.getElementById("sidebar");
        const shell = document.querySelector(".shell");
        const skip = document.querySelector(".skip");
        const opener = document.querySelector('[data-action="menu"]');
        const mobile = window.matchMedia("(max-width: 1023px)");

        if (sidebar && shell && opener) {
            function setMenu(open) {
                document.body.classList.toggle("menu-open", open);
                sidebar.inert = mobile.matches && !open;
                shell.inert = open;
                if (skip) skip.inert = open;
                opener.setAttribute("aria-expanded", String(open));
                if (open) sidebar.querySelector(".sidebar-close").focus();
            }

            function closeMenu() {
                const wasOpen = document.body.classList.contains("menu-open");
                setMenu(false);
                if (wasOpen && mobile.matches) opener.focus();
            }

            setMenu(false);
            mobile.addEventListener("change", closeMenu);
            opener.addEventListener("click", function (event) {
                event.preventDefault();
                setMenu(true);
            });
            document.querySelectorAll('[data-action="menu-close"]').forEach(function (link) {
                link.addEventListener("click", function (event) {
                    event.preventDefault();
                    closeMenu();
                });
            });
            document.addEventListener("keydown", function (event) {
                if (event.key === "Escape" && document.body.classList.contains("menu-open")) {
                    closeMenu();
                }
            });
        }

        // A select change performs the same GET as the visible submit button.
        document.querySelectorAll("form[data-autosubmit] select").forEach(function (select) {
            select.addEventListener("change", function () {
                select.form.submit();
            });
        });

        // A Zigbee diagram wider than its frame starts centred on the coordinator, and
        // only then is the hint above it shown (it is rendered hidden). The frame, not
        // the screen, is the measure: at 1024 px the sidebar leaves the frame narrower
        // than the screen.
        var zigbeeFrames = document.querySelectorAll(".zigbee-scroll");
        function showZigbeeScrollHints() {
            zigbeeFrames.forEach(function (frame) {
                var hint = frame.previousElementSibling;
                if (hint && hint.classList.contains("zigbee-scroll-hint")) {
                    hint.hidden = frame.scrollWidth <= frame.clientWidth;
                }
            });
        }
        zigbeeFrames.forEach(function (frame) {
            frame.scrollLeft = (frame.scrollWidth - frame.clientWidth) / 2;
        });
        if (zigbeeFrames.length) {
            showZigbeeScrollHints();
            window.addEventListener("resize", showZigbeeScrollHints);
        }
    });
})();
