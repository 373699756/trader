(function () {
  "use strict";

  function create(content) {
    let profile = "";
    let code = "";
    let sections = [];
    const requests = new Map();

    function clear() {
      for (const request of requests.values()) request.controller.abort();
      requests.clear();
      sections = [];
      code = "";
      content.replaceChildren();
    }

    function evidenceKey(button) {
      return JSON.stringify([...new Set(JSON.parse(button.dataset.companyDocuments))].sort());
    }

    function renderRequest(button, request) {
      button.disabled = request.state === "loading";
      const result = button.nextElementSibling;
      if (request.state === "loading" || request.state === "failed") {
        result.textContent = button.disabled ? "正在读取本地证据…" : "本地证据读取失败，可稍后重试。";
        return;
      }
      result.replaceChildren();
      for (const entry of request.documents) {
        const line = document.createElement("p");
        const link = document.createElement("a");
        link.textContent = entry.title;
        if (typeof entry.url === "string" && /^https?:\/\//.test(entry.url)) {
          link.href = entry.url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
        }
        line.append(link, ` · ${entry.body_checked ? "正文已提取" : "正文待核实"}`);
        result.append(line);
      }
      if (!result.childNodes.length) result.textContent = "本地证据当前不可用；评分仍沿用该记录保存的账本。";
    }

    function render(item, snapshot, nextProfile) {
      if (item.code !== code || nextProfile !== profile) clear();
      code = item.code;
      profile = nextProfile;
      const next = document.createElement("template");
      next.innerHTML = window.TraderRender.drawer(item, snapshot);
      const nodes = [...next.content.children];
      const activeKeys = new Set();
      for (const [index, node] of nodes.entries()) {
        const markup = node.outerHTML;
        const changed = markup !== sections[index];
        for (const button of node.querySelectorAll("[data-company-documents]")) {
          const key = evidenceKey(button);
          activeKeys.add(key);
          if (changed && requests.has(key)) renderRequest(button, requests.get(key));
        }
        if (changed) {
          if (content.children[index]) content.children[index].replaceWith(node);
          else content.append(node);
          sections[index] = markup;
        }
      }
      while (content.children.length > nodes.length) content.lastElementChild.remove();
      sections.length = nodes.length;
      for (const [key, request] of requests) {
        if (!activeKeys.has(key)) {
          requests.delete(key);
          request.controller.abort();
        }
      }
    }

    function updateEvidence(key, request) {
      for (const button of content.querySelectorAll("[data-company-documents]")) {
        if (evidenceKey(button) === key) renderRequest(button, request);
      }
    }

    content.addEventListener("click", async (event) => {
      const button = event.target.closest("[data-company-documents]");
      if (!button || !code) return;
      const key = evidenceKey(button);
      if (requests.get(key)?.state === "loading") return;
      const request = { controller: new AbortController(), state: "loading", documents: [] };
      requests.set(key, request);
      updateEvidence(key, request);
      const query = new URLSearchParams();
      if (profile) query.set("profile", profile);
      for (const id of JSON.parse(key)) query.append("evidence_id", id);
      const timeout = window.setTimeout(() => request.controller.abort(), 8000);
      try {
        const response = await fetch(`/api/company/${encodeURIComponent(code)}/documents?${query}`, {
          cache: "no-store", signal: request.controller.signal,
        });
        if (!response.ok) throw new Error("evidence_unavailable");
        const payload = await response.json();
        if (!Array.isArray(payload.documents)) throw new Error("evidence_shape_invalid");
        request.documents = payload.documents;
        request.state = "ready";
      } catch (_error) {
        request.state = "failed";
      } finally {
        window.clearTimeout(timeout);
        if (requests.get(key) === request) updateEvidence(key, request);
      }
    });
    return { clear, render };
  }

  window.TraderDetailDrawer = Object.freeze({ create });
})();
