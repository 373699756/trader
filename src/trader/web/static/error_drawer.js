(function () {
  "use strict";

  const { observationSummary } = window.TraderStatusHealth;

  function createErrorDrawer(dom, beforeOpen, onVisibilityChange) {
    let issues = [];
    let context = [];
    let companySource = null;
    let returnFocus = null;
    const notify = () => {
      if (typeof onVisibilityChange === "function") onVisibilityChange();
    };
    const close = (restoreFocus) => {
      const wasOpen = dom.observationDrawer.classList.contains("is-open");
      dom.observationDrawer.classList.remove("is-open");
      dom.observationDrawer.setAttribute("aria-hidden", "true");
      dom.errorDetailsButton.setAttribute("aria-expanded", "false");
      notify();
      if (wasOpen && restoreFocus && returnFocus && typeof returnFocus.focus === "function") returnFocus.focus();
      returnFocus = null;
    };
    const open = () => {
      if (dom.errorDetailsButton.disabled) return;
      if (typeof beforeOpen === "function") beforeOpen();
      returnFocus = document.activeElement;
      dom.observationErrorContent.innerHTML = observationSummary(issues, context, companySource);
      dom.observationDrawer.classList.add("is-open");
      dom.observationDrawer.setAttribute("aria-hidden", "false");
      dom.errorDetailsButton.setAttribute("aria-expanded", "true");
      notify();
      dom.observationDrawerClose.focus();
    };
    dom.errorDetailsButton.addEventListener("click", open);
    dom.observationDrawerClose.addEventListener("click", () => close(true));
    dom.observationErrorContent.addEventListener("click", copyRuntimeCode);
    return {
      close,
      isOpen: () => dom.observationDrawer.classList.contains("is-open"),
      setIssues: (nextIssues, nextContext, nextCompanySource) => {
        companySource = nextCompanySource;
        issues = nextIssues;
        context = nextContext;
        if (!dom.observationDrawer.classList.contains("is-open")) return;
        dom.observationErrorContent.innerHTML = observationSummary(issues, context, companySource);
      },
    };
  }

  async function copyRuntimeCode(event) {
    const button = event.target.closest("button[data-copy-code]");
    if (!button) return;
    const code = button.dataset.copyCode || "";
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(code);
      } else {
        copyTextFallback(code);
      }
      button.textContent = "已复制";
    } catch (_error) {
      selectRuntimeCode(button.previousElementSibling);
      button.textContent = "已选中，请复制";
    }
  }

  function copyTextFallback(value) {
    const input = document.createElement("textarea");
    input.value = value;
    input.setAttribute("readonly", "");
    input.style.position = "fixed";
    input.style.opacity = "0";
    document.body.append(input);
    input.select();
    const copied = document.execCommand("copy");
    input.remove();
    if (!copied) throw new Error("copy_unavailable");
  }

  function selectRuntimeCode(codeElement) {
    if (!codeElement || typeof document.createRange !== "function" || typeof window.getSelection !== "function") return;
    const range = document.createRange();
    range.selectNodeContents(codeElement);
    const selectionRange = window.getSelection();
    if (!selectionRange) return;
    selectionRange.removeAllRanges();
    selectionRange.addRange(range);
  }

  window.TraderErrorDrawer = Object.freeze({ createErrorDrawer });
})();
