"use strict";

(() => {
    const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
    const themeButton = document.getElementById("theme");
    const root = document.documentElement;
    let storedTheme = document.documentElement.dataset.theme || null;
    try {
        storedTheme = localStorage.getItem("jp-theme") || storedTheme;
    } catch (error) {
        if (!(error instanceof DOMException)) throw error;
    }
    const initialTheme = storedTheme === "light" || storedTheme === "dark" ? storedTheme : "dark";
    root.dataset.theme = initialTheme;
    if (themeButton) {
        themeButton.setAttribute("aria-pressed", String(initialTheme === "dark"));
        themeButton.setAttribute("aria-label", `Switch to ${initialTheme === "dark" ? "light" : "dark"} mode`);
        const pour = document.getElementById("pour");
        if (pour) {
            themeButton.append(pour);
            pour.classList.add("go");
        }
        const setTheme = nextTheme => {
            root.dataset.theme = nextTheme;
            themeButton.setAttribute("aria-pressed", String(nextTheme === "dark"));
            themeButton.setAttribute("aria-label", `Switch to ${nextTheme === "dark" ? "light" : "dark"} mode`);
            try {
                localStorage.setItem("jp-theme", nextTheme);
            } catch (error) {
                if (!(error instanceof DOMException)) throw error;
            }
        };
        themeButton.addEventListener("click", () => {
            const nextTheme = root.dataset.theme === "dark" ? "light" : "dark";
            setTheme(nextTheme);
            if (pour && !reducedMotion.matches) {
                const wave = document.createElement("span");
                wave.className = "ly";
                pour.replaceChildren(wave);
            }
        });
    }

    const indicator = document.getElementById("ind");
    const primaryNav = document.getElementById("primary-nav");
    function moveIndicator(animate = false) {
        const activeLink = primaryNav?.querySelector("a[aria-current='page']");
        if (!indicator || !primaryNav) return;
        if (!activeLink) {
            indicator.style.opacity = "0";
            return;
        }
        const navRect = primaryNav.getBoundingClientRect();
        const linkRect = activeLink.getBoundingClientRect();
        if (!animate) indicator.style.transition = "none";
        indicator.style.width = `${linkRect.width}px`;
        indicator.style.height = `${linkRect.height}px`;
        indicator.style.transform = `translate(${linkRect.left - navRect.left}px, ${linkRect.top - navRect.top}px)`;
        indicator.style.opacity = "1";
        if (animate) {
            indicator.classList.remove("go");
            void indicator.offsetWidth;
            indicator.classList.add("go");
        } else {
            void indicator.offsetWidth;
            indicator.style.transition = "";
        }
    }
    const previousPage = document.referrer ? new URL(document.referrer) : null;
    moveIndicator(Boolean(previousPage && previousPage.origin === window.location.origin));
    window.addEventListener("resize", () => moveIndicator());

    const steps = document.querySelector(".landing-steps");
    if (steps && "IntersectionObserver" in window && !reducedMotion.matches) {
        const reveal = new IntersectionObserver(entries => {
            for (const entry of entries) {
                if (!entry.isIntersecting) continue;
                reveal.unobserve(entry.target);
                if (!reducedMotion.matches) entry.target.classList.add("is-revealed");
            }
        });
        for (const card of steps.children) {
            if (card.getBoundingClientRect().top >= window.innerHeight) reveal.observe(card);
        }
        window.addEventListener("pagehide", () => reveal.disconnect(), { once: true });
    }

    function feedback(control) {
        if (!control || reducedMotion.matches) return;
        control.classList.remove("jp-feedback");
        void control.offsetWidth;
        control.classList.add("jp-feedback");
    }
    document.addEventListener("click", event => {
        if (event.target instanceof Element) feedback(event.target.closest("a.btn[target='_blank']"));
    });
    document.addEventListener("submit", event => feedback(event.submitter));
    document.addEventListener("change", event => {
        if (event.target.matches("select[name='status']")) feedback(event.target);
    });

    const offlineScreen = document.getElementById("offline-screen");
    if (offlineScreen) {
        const updateOfflineScreen = () => {
            offlineScreen.hidden = navigator.onLine;
            document.body.classList.toggle("is-offline", !navigator.onLine);
        };
        window.addEventListener("offline", updateOfflineScreen);
        window.addEventListener("online", updateOfflineScreen);
        offlineScreen.querySelector("[data-offline-retry]")?.addEventListener("click", () => location.reload());
        updateOfflineScreen();
    }

    document.addEventListener("click", event => {
        const button = event.target instanceof Element ? event.target.closest("[data-password-toggle]") : null;
        if (!button) return;
        const inputId = button.getAttribute("aria-controls");
        const input = inputId ? document.getElementById(inputId) : null;
        if (!(input instanceof HTMLInputElement)) {
            throw new Error("Password visibility control has no matching input.");
        }
        const visible = input.type === "password";
        input.type = visible ? "text" : "password";
        button.textContent = visible ? "Hide" : "Show";
        button.setAttribute("aria-label", `${visible ? "Hide" : "Show"} password`);
    });

    const loader = document.getElementById("page-loader");
    if (!loader) return;
    let pending = false;
    let loaderTimer;
    function resetLoader() {
        pending = false;
        window.clearTimeout(loaderTimer);
        loader.classList.remove("is-active");
        loader.setAttribute("aria-hidden", "true");
    }
    window.addEventListener("pageshow", resetLoader);
    window.addEventListener("pagehide", resetLoader);
    function showLoader() {
        if (!pending) return;
        loader.classList.add("is-active");
        loader.setAttribute("aria-hidden", "false");
    }
    function isLocalNavigation(anchor) {
        if (!anchor || anchor.target || anchor.hasAttribute("download") ||
            anchor.getAttribute("href")?.startsWith("#")) return false;
        try {
            const destination = new URL(anchor.href, location.href);
            return destination.origin === location.origin && !destination.pathname.startsWith("/static/") &&
                !(destination.pathname === location.pathname && destination.search === location.search);
        } catch (error) {
            if (error instanceof TypeError) return false;
            throw error;
        }
    }
    document.addEventListener("click", event => {
        if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const anchor = event.target instanceof Element ? event.target.closest("a") : null;
        if (isLocalNavigation(anchor)) {
            // Let later handlers claim in-page selections before showing a page loader.
            window.queueMicrotask(() => {
                if (event.defaultPrevented) return;
                pending = true;
                loaderTimer = window.setTimeout(showLoader, 350);
            });
        }
    });
    document.addEventListener("submit", event => {
        if (!event.defaultPrevented && event.target instanceof HTMLFormElement && !event.target.target &&
                new URL(event.target.action, location.href).origin === location.origin) {
            window.queueMicrotask(() => {
                if (event.defaultPrevented) return;
                pending = true;
                loaderTimer = window.setTimeout(showLoader, 350);
            });
        }
    });
})();

;(() => {
  // Busy state and double-submit guard. Runs after page handlers; never disables fields.
  const busy = new Set();
  const clear = (form) => { busy.delete(form); form.querySelectorAll('[aria-busy]').forEach((b) => b.removeAttribute('aria-busy')); };
  window.addEventListener('submit', (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.method === 'dialog' || form.target === '_blank') return;
    if (busy.has(form)) { event.preventDefault(); return; }
    busy.add(form);
    if (event.submitter) event.submitter.setAttribute('aria-busy', 'true');
    setTimeout(() => clear(form), 10000);
  });
  window.addEventListener('pageshow', () => [...busy].forEach(clear));

  const button = (cls, text, label) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = cls; b.textContent = text;
    if (label) b.setAttribute('aria-label', label);
    return b;
  };
  document.querySelectorAll('.notice[role="status"]').forEach((notice) => {
    const close = button('jp-x', '×', 'Dismiss message');
    close.addEventListener('click', () => notice.remove());
    notice.append(close);
    if (notice.hasAttribute('data-persistent')) return;

    function dismissAfterReading() {
      if (!notice.isConnected) return;
      if (notice.matches(':hover, :focus-within')) {
        setTimeout(dismissAfterReading, 1000);
        return;
      }
      if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        notice.remove();
        return;
      }
      const fade = notice.animate([{ opacity: 1 }, { opacity: 0 }], 180);
      fade.onfinish = () => notice.remove();
    }

    setTimeout(dismissAfterReading, 10000);
  });
  document.querySelectorAll('input[type="password"]').forEach((input) => {
    // Skip fields that already have their own show/hide button.
    const box = input.closest('label') || input.parentElement;
    if (box.querySelector('button') || box.parentElement.querySelector('[aria-controls="' + input.id + '"], .inputbox button')) return;
    const toggle = button('jp-pw', 'Show password');
    toggle.addEventListener('click', () => {
      const show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      toggle.textContent = show ? 'Hide password' : 'Show password';
    });
    (input.closest('label') || input).after(toggle);
  });
  // Quick filter for long tables, with a no-results state.
  document.querySelectorAll('table').forEach((table) => {
    const rows = table.tBodies[0] ? [...table.tBodies[0].rows] : [];
    if (rows.length < 9) return;
    const input = document.createElement('input');
    input.type = 'search'; input.className = 'jp-filter'; input.placeholder = 'Filter the rows on this page';
    input.setAttribute('aria-label', input.placeholder);
    const none = document.createElement('p');
    none.className = 'sub'; none.setAttribute('role', 'status');
    input.addEventListener('input', () => {
      const query = input.value.trim().toLowerCase();
      let shown = 0;
      rows.forEach((row) => { row.hidden = !row.textContent.toLowerCase().includes(query); if (!row.hidden) shown += 1; });
      none.textContent = shown ? '' : 'No rows match your filter.';
    });
    table.before(input); table.after(none);
  });
  const top = button('jp-top', '↑', 'Back to top');
  top.hidden = true;
  top.addEventListener('click', () => window.scrollTo({top: 0}));
  document.body.append(top);
  addEventListener('scroll', () => { top.hidden = scrollY < 700; }, {passive: true});
})();
document.addEventListener('click', (event) => {
  if (event.target.closest('[data-open-packs]')) document.getElementById('rc-pop').showModal();
});

;(() => {
  // Thin progress bar for page changes and background requests.
  const bar = document.createElement('div');
  bar.className = 'jp-progress'; bar.hidden = true; bar.setAttribute('aria-hidden', 'true');
  document.body.append(bar);
  let active = 0;
  let timer;
  const update = () => {
    clearTimeout(timer);
    if (!active) bar.hidden = true;
    else timer = setTimeout(() => { bar.hidden = false; }, 150);
  };
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (...args) => {
    active += 1; update();
    return nativeFetch(...args).finally(() => { active = Math.max(0, active - 1); update(); });
  };
  window.addEventListener('beforeunload', () => { bar.hidden = false; });
  window.addEventListener('pageshow', () => { active = 0; update(); });
})();
