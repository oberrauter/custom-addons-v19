/** @odoo-module **/

/**
 * Freundlicher Email-Erkennungs-Hinweis im Webshop & bei Event-Anmeldung.
 *
 * Hängt sich an alle Email-Inputs in <form>-Elementen, prüft beim Blur
 * (mit kleinem Debounce) gegen /partner_dedup/check_email und blendet einen
 * dezenten Hinweis unter dem Feld ein.
 */

const ENDPOINT = "/partner_dedup/check_email";
const DEBOUNCE_MS = 350;
const HINT_CLASS = "partner-dedup-hint";

async function jsonRpc(url, params) {
    const response = await fetch(url, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            Accept: "application/json",
        },
        credentials: "same-origin",
        body: JSON.stringify({
            jsonrpc: "2.0",
            method: "call",
            params: params || {},
            id: Math.floor(Math.random() * 1e9),
        }),
    });
    if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
    }
    const data = await response.json();
    if (data.error) {
        throw new Error(data.error.message || "RPC error");
    }
    return data.result;
}

function ensureHint(input) {
    let hint = input.parentElement && input.parentElement.querySelector("." + HINT_CLASS);
    if (!hint) {
        hint = document.createElement("div");
        hint.className = HINT_CLASS + " alert mt-2 py-2 small";
        hint.style.display = "none";
        hint.setAttribute("role", "status");
        hint.setAttribute("aria-live", "polite");
        input.insertAdjacentElement("afterend", hint);
    }
    return hint;
}

function renderHint(hint, res) {
    if (!res || !res.known) {
        hint.style.display = "none";
        hint.textContent = "";
        return;
    }
    hint.style.display = "block";
    hint.classList.remove("alert-info", "alert-warning");
    while (hint.firstChild) hint.removeChild(hint.firstChild);

    if (res.has_login) {
        hint.classList.add("alert-warning");
        hint.appendChild(document.createTextNode(res.message + " "));
        if (res.login_url) {
            const link = document.createElement("a");
            link.href = res.login_url;
            link.className = "alert-link";
            link.textContent = res.login_label || "Zum Login";
            hint.appendChild(link);
        }
    } else {
        hint.classList.add("alert-info");
        hint.appendChild(document.createTextNode(res.message));
    }
}

function isEmailInput(input) {
    if (!input || input.tagName !== "INPUT") return false;
    const t = (input.type || "").toLowerCase();
    const n = (input.name || "").toLowerCase();
    if (t === "email") return true;
    if (n === "email" || n.endsWith("[email]") || n.includes("email")) return true;
    return false;
}

function debounce(fn, ms) {
    let timer = null;
    return function (...args) {
        if (timer) clearTimeout(timer);
        timer = setTimeout(() => fn.apply(this, args), ms);
    };
}

async function checkAndRender(input) {
    const value = (input.value || "").trim();
    const hint = ensureHint(input);
    if (!value || value.length < 5 || !value.includes("@")) {
        hint.style.display = "none";
        return;
    }
    try {
        const res = await jsonRpc(ENDPOINT, { email: value });
        renderHint(hint, res);
    } catch (err) {
        // Stumm bleiben bei Fehlern — Form-Funktion nicht stören
        hint.style.display = "none";
    }
}

function bindInput(input) {
    if (!isEmailInput(input)) return;
    if (input.dataset.dedupBound === "1") return;
    input.dataset.dedupBound = "1";
    const handler = debounce(() => checkAndRender(input), DEBOUNCE_MS);
    input.addEventListener("blur", handler);
    input.addEventListener("change", handler);
}

function scan(root) {
    const inputs = (root || document).querySelectorAll("form input");
    inputs.forEach(bindInput);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => scan(document));
} else {
    scan(document);
}

// Auch nachträglich gerenderte Forms (Wizards, dynamisch geladene Templates) erfassen
const observer = new MutationObserver((mutations) => {
    for (const m of mutations) {
        m.addedNodes.forEach((node) => {
            if (node.nodeType !== 1) return;
            if (node.tagName === "INPUT") bindInput(node);
            if (node.querySelectorAll) scan(node);
        });
    }
});

if (document.body) {
    observer.observe(document.body, { childList: true, subtree: true });
} else {
    document.addEventListener("DOMContentLoaded", () => {
        observer.observe(document.body, { childList: true, subtree: true });
    });
}
