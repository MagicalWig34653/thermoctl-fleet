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

        const avatarMenu = document.querySelector(".avatar-menu");
        if (avatarMenu) {
            const avatarToggle = avatarMenu.querySelector("summary");
            avatarToggle.setAttribute("aria-expanded", String(avatarMenu.open));
            avatarMenu.addEventListener("toggle", function () {
                avatarToggle.setAttribute("aria-expanded", String(avatarMenu.open));
            });
            document.addEventListener("click", function (event) {
                if (!avatarMenu.contains(event.target)) avatarMenu.open = false;
            });
            avatarMenu.addEventListener("keydown", function (event) {
                if (event.key === "Escape" && avatarMenu.open) {
                    avatarMenu.open = false;
                    avatarToggle.focus();
                }
            });
        }

        // A select change performs the same GET as the visible submit button.
        document.querySelectorAll("form[data-autosubmit] select").forEach(function (select) {
            select.addEventListener("change", function () {
                select.form.submit();
            });
        });

        // A Zigbee diagram wider than its frame starts centred on its weak devices (all
        // of them together, those without a path included), or on its middle if none is
        // weak; if the weak ones are wider than the frame they stay centred and the hint
        // says the rest is a scroll away. Only then is the hint above it shown (it is
        // rendered hidden). The frame, not the screen, is the measure: at 1024 px the
        // sidebar leaves the frame narrower than the screen. A resize centres again
        // until the user has scrolled the frame himself, and again once it has fitted.
        var zigbeeFrames = document.querySelectorAll(".zigbee-scroll");
        function centreZigbeeFrame(frame) {
            var target = frame.scrollWidth / 2;
            var weak = frame.querySelectorAll('.zigbee-node[data-weak="true"]');
            if (weak.length) {
                var box = frame.getBoundingClientRect();
                var offset = frame.scrollLeft - box.left - frame.clientLeft;
                var left = Infinity;
                var right = -Infinity;
                weak.forEach(function (node) {
                    var r = node.getBoundingClientRect();
                    left = Math.min(left, r.left + offset);
                    right = Math.max(right, r.right + offset);
                });
                target = (left + right) / 2;
            }
            var most = frame.scrollWidth - frame.clientWidth;
            frame.scrollLeft = Math.max(0, Math.min(most, target - frame.clientWidth / 2));
            frame.dataset.centredAt = String(frame.scrollLeft);
        }
        function showZigbeeScrollHints() {
            zigbeeFrames.forEach(function (frame) {
                // Once the whole diagram fits, there is nothing the user scrolled to any
                // more (the browser has set the frame back to 0): centre again later.
                if (frame.scrollWidth <= frame.clientWidth) {
                    delete frame.dataset.userScrolled;
                }
                if (frame.dataset.userScrolled !== "true") {
                    centreZigbeeFrame(frame);
                }
                var hint = frame.previousElementSibling;
                if (hint && hint.classList.contains("zigbee-scroll-hint")) {
                    hint.hidden = frame.scrollWidth <= frame.clientWidth;
                }
            });
        }
        zigbeeFrames.forEach(function (frame) {
            frame.addEventListener("scroll", function () {
                // Our own centring fires this event too; only a different spot is the user.
                if (Math.abs(frame.scrollLeft - Number(frame.dataset.centredAt)) > 1) {
                    frame.dataset.userScrolled = "true";
                }
            });
        });
        if (zigbeeFrames.length) {
            showZigbeeScrollHints();
            window.addEventListener("resize", showZigbeeScrollHints);
        }
    });
})();
