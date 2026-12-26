(() => {
  const panel = document.getElementById("case-export");
  if (!panel) return;
  const preview = panel.querySelector("[data-export-preview]");
  const copy = panel.querySelector("[data-export-copy]");
  const downloads = [...panel.querySelectorAll("[data-export-format]")];
  const buttons = [preview, copy, ...downloads];
  const output = panel.querySelector("[data-export-output]");
  const result = panel.querySelector("[data-export-result]");
  const status = panel.querySelector("[data-export-status]");
  const details = panel.querySelector("[data-export-details]");
  const textarea = panel.querySelector("[data-export-text]");
  const number = new Intl.NumberFormat("ru");
  const partial = panel.querySelector('[data-export-mode][value="partial"]');
  const selection = panel.querySelector("[data-export-selection]");
  const logs = [...panel.querySelectorAll("[data-export-log]")];
  const count = panel.querySelector("[data-export-count]");
  let snapshot = null;
  let operation = null;

  function clear(message = "") {
    snapshot = null;
    textarea.value = "";
    details.textContent = "";
    output.hidden = true;
    result.hidden = true;
    status.textContent = message;
  }

  function selectedIds() {
    return logs.filter(log => log.checked).map(log => log.value);
  }

  function updateSelection() {
    const total = selectedIds().length;
    selection.hidden = !partial.checked;
    panel.querySelector("[data-export-full]").hidden = partial.checked;
    count.textContent = total
      ? `Выбрано — ${total}. Исключено логов — ${logs.length - total}.`
      : "Выберите хотя бы один лог.";
    preview.disabled = Boolean(operation) || (partial.checked && !total);
  }

  panel.addEventListener("change", event => {
    if (!event.target.matches("[data-export-mode], [data-export-log]")) return;
    operation?.abort();
    clear();
    updateSelection();
  });
  updateSelection();

  async function checkedResponse(query, signal) {
    const url = new URL(panel.dataset.exportUrl, location.href);
    url.search = new URLSearchParams(query);
    if (partial.checked) {
      url.searchParams.set("mode", "partial");
      for (const id of selectedIds()) url.searchParams.append("log", id);
    }
    const response = await fetch(url, { cache: "no-store", redirect: "error", signal });
    if (response.status === 404 || response.status === 409) {
      throw new Error("Инцидент изменился. Подготовьте новый предпросмотр.");
    }
    if (!response.ok || response.headers.get("X-L2Tool-Privacy") !== "verified") {
      throw new Error("Проверка не пройдена. История недоступна.");
    }
    return response;
  }

  async function checkedSnapshot(query, signal) {
    const response = await checkedResponse(query, signal);
    const snapshot = await response.json();
    if (snapshot.partial !== partial.checked ||
        !Number.isSafeInteger(snapshot.excluded) || snapshot.excluded < 0 ||
        (partial.checked && snapshot.logs !== selectedIds().length) ||
        typeof snapshot.text !== "string" || snapshot.text.includes("\r") ||
        typeof snapshot.revision !== "string" || !snapshot.revision ||
        !Number.isSafeInteger(snapshot.images) || snapshot.images < 0 ||
        !Number.isSafeInteger(snapshot.logs) || snapshot.logs < 0 ||
        new TextEncoder().encode(snapshot.text).length !== snapshot.bytes) {
      throw new Error("Сервер вернул неполную историю. Подготовьте новый предпросмотр.");
    }
    return snapshot;
  }

  async function perform(message, action) {
    if (operation) return;
    const controller = new AbortController();
    operation = controller;
    status.textContent = message;
    for (const button of buttons) button.disabled = true;
    try {
      await action(controller.signal);
    } catch (error) {
      if (!controller.signal.aborted) {
        clear(error instanceof SyntaxError || error instanceof TypeError
          ? "Не удалось получить историю. Подготовьте новый предпросмотр."
          : error.message);
      }
    } finally {
      operation = null;
      for (const button of buttons) button.disabled = false;
      updateSelection();
    }
  }

  preview.addEventListener("click", () => {
    if (operation) return;
    clear();
    perform("Обезличиваем и проверяем историю…", async signal => {
      const current = await checkedSnapshot({}, signal);
      if (signal.aborted) return;
      snapshot = current;
      textarea.value = current.text;
      details.textContent = `${current.partial ? "Частичная история" : "Полная история"}. Включено логов — ${number.format(current.logs)}. Исключено логов — ${number.format(current.excluded)}. Исключено скриншотов — ${number.format(current.images)}. Размер — ${number.format(current.bytes)} Б.`;
      output.hidden = result.hidden = false;
      status.textContent = "Проверка пройдена.";
    });
  });

  copy.addEventListener("click", () => {
    const expected = snapshot;
    if (!expected) return;
    perform("Проверяем актуальность истории…", async signal => {
      const current = await checkedSnapshot({ revision: expected.revision }, signal);
      if (signal.aborted) return;
      if (current.revision !== expected.revision || current.text !== expected.text) {
        throw new Error("История изменилась. Подготовьте новый предпросмотр.");
      }
      try {
        await navigator.clipboard.writeText(current.text);
        if (!signal.aborted) status.textContent = "История скопирована.";
      } catch {
        if (signal.aborted) return;
        textarea.focus();
        textarea.select();
        status.textContent = "Браузер заблокировал буфер. Текст выделен. Нажмите Ctrl+C или ⌘C.";
      }
    });
  });

  for (const button of downloads) {
    button.addEventListener("click", () => {
      const expected = snapshot;
      if (!expected) return;
      const format = button.dataset.exportFormat;
      perform("Проверяем актуальность истории…", async signal => {
        const response = await checkedResponse({ revision: expected.revision, format }, signal);
        const blob = await response.blob();
        if (signal.aborted) return;
        if (blob.size !== expected.bytes || await blob.text() !== expected.text) {
          throw new Error("История изменилась. Подготовьте новый предпросмотр.");
        }
        if (signal.aborted) return;
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `incident${expected.partial ? "-partial" : ""}.${format}`;
        link.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
        status.textContent = "Файл подготовлен.";
      });
    });
  }

  document.addEventListener("submit", event => {
    if (event.target.method !== "post") return;
    if (!snapshot && !operation) return;
    operation?.abort();
    clear("Подготовьте новый предпросмотр после сохранения изменений.");
  }, true);
  window.addEventListener("pagehide", () => {
    operation?.abort();
    clear();
  });
})();
