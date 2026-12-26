(() => {
  const workspace = document.getElementById("case-logs");
  if (!workspace) return;

  const upload = workspace.querySelector("[data-log-upload]");
  const editor = document.getElementById("case-log-input");
  const dropZone = workspace.querySelector("[data-log-drop]");
  const picker = upload.elements.files;
  const fileStatus = workspace.querySelector("[data-log-files]");

  function showSelectedFiles() {
    const files = Array.from(picker.files);
    fileStatus.hidden = files.length === 0;
    fileStatus.textContent = files.map(file => file.name).join(", ");
  }

  picker.addEventListener("change", showSelectedFiles);
  dropZone.addEventListener("dragover", event => {
    event.preventDefault();
    dropZone.classList.add("is-dragging");
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("is-dragging"));
  dropZone.addEventListener("drop", event => {
    event.preventDefault();
    dropZone.classList.remove("is-dragging");
    const files = event.dataTransfer?.files;
    if (!files?.length) return;
    picker.files = files;
    showSelectedFiles();
  });

  document.addEventListener("click", event => {
    const link = event.target.closest("[data-case-log-add]");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    workspace.querySelector("[data-log-add-panel]").open = true;
    upload.elements.source.value = link.dataset.source || "";
    upload.elements.source_link.value = link.dataset.sourceLink || "";
    upload.elements.call_ref.value = link.dataset.callRef || "";
    if (upload.elements.call_ref.selectedIndex < 0) upload.elements.call_ref.value = "";
    window.setTimeout(() => editor.focus(), 0);
  });

  // Changing the label also discards a prefilled URL for the former source.
  workspace.addEventListener("input", event => {
    if (event.target.name === "source" && event.target.form?.elements.source_link) {
      event.target.form.elements.source_link.value = "";
    }
  });

  const sourceFilter = workspace.querySelector("[data-log-source-filter]");
  const logSearch = workspace.querySelector("[data-log-list-search]");
  const clearFilters = workspace.querySelector("[data-log-filter-clear]");
  const entries = Array.from(workspace.querySelectorAll("[data-log-item]"));
  if (sourceFilter && logSearch && clearFilters) {
    workspace.querySelector("[data-log-controls]").hidden = false;

    function filterLogs() {
      const query = logSearch.value.trim().toLowerCase();
      let found = false;
      for (const entry of entries) {
        const sourceMatches = !sourceFilter.value || entry.dataset.source === sourceFilter.value;
        entry.hidden = !sourceMatches || !entry.dataset.searchText.toLowerCase().includes(query);
        found ||= !entry.hidden;
      }
      clearFilters.hidden = !sourceFilter.value && !query;
      workspace.querySelector("[data-log-filter-empty]").hidden = found;
    }

    sourceFilter.addEventListener("change", filterLogs);
    logSearch.addEventListener("input", filterLogs);
    clearFilters.addEventListener("click", () => {
      sourceFilter.value = "";
      logSearch.value = "";
      filterLogs();
      logSearch.focus();
    });
  }

  const callSearch = document.querySelector("[data-case-call-search]");
  if (callSearch) {
    const rows = [...document.querySelectorAll("[data-case-call-row]")];
    const opened = new Map();
    callSearch.closest("[data-case-call-tools]").hidden = false;
    callSearch.addEventListener("input", () => {
      const tokens = callSearch.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      let found = false;
      for (const row of rows) {
        const text = `${row.dataset.callDay} ${row.textContent.toLowerCase()}`;
        row.hidden = !tokens.every(token => text.includes(token));
        found ||= !row.hidden;
        if (tokens.length && !row.hidden) {
          for (let parent = row.parentElement; parent && parent.id !== "case-call-history";
               parent = parent.parentElement) {
            if (parent.tagName !== "DETAILS") continue;
            if (!opened.has(parent)) opened.set(parent, parent.open);
            parent.open = true;
          }
        }
      }
      if (!tokens.length) {
        for (const [panel, wasOpen] of opened) panel.open = wasOpen;
        opened.clear();
      }
      document.querySelector("[data-case-call-empty]").hidden = found || !tokens.length;
    });
  }

  function showLinkedLog() {
    const hash = window.location.hash;
    if (!/^#case-log-[0-9]+$/.test(hash)) return;
    const target = document.getElementById(hash.slice(1));
    if (target) {
      target.open = true;
      if (target.hidden && clearFilters) clearFilters.click();
    }
  }

  showLinkedLog();
  window.addEventListener("hashchange", showLinkedLog);

  const pageSize = 250;
  const errorLevel = /\b(?:ERROR|FATAL|CRITICAL)\b/i;
  const warningLevel = /\bWARN(?:ING)?\b/i;

  function lineArray(text) {
    return text.split(/\r\n|\n|\r/);
  }

  function logLevel(line) {
    if (errorLevel.test(line)) return "error";
    if (warningLevel.test(line)) return "warn";
    return "";
  }

  function addText(container, text, query) {
    const match = query ? text.toLowerCase().indexOf(query) : -1;
    if (match < 0) {
      container.textContent = text;
      return;
    }
    const highlight = document.createElement("mark");
    highlight.textContent = text.slice(match, match + query.length);
    container.append(text.slice(0, match), highlight, text.slice(match + query.length));
  }

  function setupHint(entry) {
    const button = entry.querySelector("[data-log-hint]");
    if (button.disabled) return;
    const status = entry.querySelector("[data-hint-status]");
    const result = entry.querySelector("[data-hint-result]");
    const text = result.querySelector("p");
    button.addEventListener("click", async () => {
      button.disabled = true;
      result.hidden = true;
      text.textContent = "";
      status.textContent = "Проверяем лог и запрашиваем подсказку…";
      try {
        const response = await fetch(button.dataset.logHint, {
          method: "POST",
          body: new URLSearchParams({ csrf_token: entry.querySelector('[name="csrf_token"]').value }),
          redirect: "error",
          cache: "no-store",
        });
        if (!response.headers.get("content-type")?.startsWith("text/plain")) {
          throw new Error();
        }
        const message = await response.text();
        if (!response.ok) {
          status.textContent = message;
          return;
        }
        text.textContent = message;
        result.hidden = false;
        status.textContent = "Подсказка готова. Она не сохраняется в истории.";
      } catch {
        status.textContent = "Не удалось получить подсказку. Обновите страницу и повторите запрос.";
      } finally {
        button.disabled = false;
      }
    });
  }

  for (const entry of entries) {
    setupHint(entry);
    const view = entry.querySelector("[data-log-view]");
    const reader = view.querySelector("[data-log-reader]");
    const search = reader.querySelector("[data-log-search]");
    const severity = reader.querySelector("[data-log-level]");
    const jsonOption = reader.querySelector("[data-log-json-option]");
    const json = reader.querySelector("[data-log-json]");
    const status = reader.querySelector("[data-log-status]");
    const lines = reader.querySelector("[data-log-lines]");
    const pages = reader.querySelector("[data-log-pages]");
    const previous = reader.querySelector("[data-log-previous]");
    const next = reader.querySelector("[data-log-next]");
    const retry = reader.querySelector("[data-log-retry]");

    const original = view.querySelector("[data-log-original]");
    const sanitized = view.querySelector("[data-log-sanitized]");
    const privacy = view.querySelector("[data-log-privacy]");
    sanitized.checked = false;
    view.querySelector("[data-log-switch]").hidden = false;

    let sourceLines = null;
    let formatted = null;
    let pending = null;
    let page = 0;

    function render() {
      if (!sourceLines) return;
      const current = json.checked && formatted ? formatted : sourceLines;
      const query = search.value.toLowerCase();
      const matches = [];
      for (const [index, text] of current.entries()) {
        if (query && !text.toLowerCase().includes(query)) continue;
        const level = logLevel(text);
        if (severity.value && severity.value !== level) continue;
        matches.push({ index, text, level });
      }

      const start = page * pageSize;
      const visible = matches.slice(start, start + pageSize);
      const result = document.createDocumentFragment();
      for (const { index, text, level } of visible) {
        const line = document.createElement("li");
        line.value = index + 1;
        if (level) line.dataset.level = level;
        const content = document.createElement("code");
        addText(content, text, query);
        line.append(content);
        result.append(line);
      }
      lines.replaceChildren(result);
      status.textContent = visible.length
        ? `Строки ${start + 1}–${start + visible.length} из ${matches.length}`
        : "Подходящих строк нет.";
      previous.disabled = page === 0;
      next.disabled = start + pageSize >= matches.length;
      pages.hidden = matches.length <= pageSize;
    }

    async function load() {
      if (pending || sourceLines) return;
      const safe = sanitized.checked;
      const request = new AbortController();
      pending = request;
      reader.hidden = false;
      retry.hidden = true;
      status.textContent = safe ? "Проверяем весь инцидент…" : "Загружаем лог…";
      try {
        const response = await fetch(safe ? sanitized.dataset.logSanitized : original.href, {
          cache: "no-store", redirect: "error", signal: request.signal,
        });
        if (response.status !== 200 || !/^text\/plain(?:;|$)/i.test(response.headers.get("content-type"))) {
          throw new Error("load failed");
        }
        if (safe && response.headers.get("X-L2Tool-Privacy") !== "verified") {
          throw new Error("unverified log");
        }
        const contents = new TextDecoder("utf-8", {ignoreBOM: true}).decode(await response.arrayBuffer());
        if (request.signal.aborted) return;
        sourceLines = lineArray(contents);
        if (view.dataset.format === "json" || /^[\s\uFEFF]*[\[{]/.test(contents)) {
          try {
            const value = JSON.parse(contents.replace(/^\uFEFF/, ""));
            formatted = lineArray(JSON.stringify(value, null, 2));
            jsonOption.hidden = false;
          } catch (_error) {
            // Keep the text of the selected version.
          }
        }
        render();
        privacy.hidden = !safe;
        if (safe) {
          privacy.textContent = "Проверка пройдена. Обезличен только текст лога. Проверьте его перед передачей.";
        }
      } catch (_error) {
        if (request.signal.aborted) return;
        clearReader();
        status.textContent = safe
          ? "Проверка не пройдена. Обезличенный текст недоступен."
          : "Не удалось загрузить лог.";
        retry.hidden = false;
      } finally {
        if (pending === request) pending = null;
      }
    }

    function clearReader() {
      pending?.abort();
      pending = null;
      sourceLines = formatted = null;
      lines.replaceChildren();
      search.value = severity.value = "";
      json.checked = false;
      jsonOption.hidden = pages.hidden = privacy.hidden = true;
      privacy.textContent = "";
      page = 0;
    }

    sanitized.addEventListener("change", () => {
      clearReader();
      original.hidden = sanitized.checked;
      load();
    });

    function refresh() {
      page = 0;
      render();
    }

    entry.addEventListener("toggle", () => {
      if (entry.open) load();
    });
    retry.addEventListener("click", load);
    search.addEventListener("input", refresh);
    severity.addEventListener("change", refresh);
    json.addEventListener("change", refresh);
    previous.addEventListener("click", () => {
      page -= 1;
      render();
    });
    next.addEventListener("click", () => {
      page += 1;
      render();
    });
    if (entry.open) load();
  }
})();
