(() => {
  const storageKey = "l2tool-theme";
  const draftKey = "l2tool-draft";
  const root = document.documentElement;
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const pendingLabels = {
    "/log-review": "Разбираем файл и ищем совпадения…",
    "/analyze": "Разбираем заявку…",
    "/secondary": "Запускаем второй этап…",
    "/call-history": "Строим ссылки по звонкам…",
    "/batch": "Обрабатываем таблицу…",
  };
  const fetchActions = new Set(["/analyze", "/secondary", "/call-history"]);

  function storedTheme() {
    try {
      const value = window.localStorage.getItem(storageKey);
      return value === "light" || value === "dark" ? value : null;
    } catch (_error) {
      return null;
    }
  }

  function saveTheme(theme) {
    try {
      window.localStorage.setItem(storageKey, theme);
    } catch (_error) {
      // The theme still works for the current page when storage is unavailable.
    }
  }

  function preferredTheme() {
    return storedTheme() || (systemTheme.matches ? "dark" : "light");
  }

  function applyTheme(theme) {
    root.dataset.theme = theme;
    root.style.colorScheme = theme;

    const toggle = document.querySelector("[data-theme-toggle]");
    if (!toggle) return;

    const dark = theme === "dark";
    const label = toggle.querySelector("[data-theme-label]");
    const icon = toggle.querySelector(".theme-icon");
    toggle.setAttribute("aria-pressed", String(dark));
    toggle.setAttribute("aria-label", dark ? "Включить светлую тему" : "Включить тёмную тему");
    if (label) label.textContent = dark ? "Светлая тема" : "Тёмная тема";
    if (icon) icon.textContent = dark ? "☀" : "☾";
  }

  applyTheme(preferredTheme());

  async function copyText(value) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
      return;
    }

    const temporary = document.createElement("textarea");
    temporary.value = value;
    temporary.setAttribute("readonly", "");
    temporary.style.position = "fixed";
    temporary.style.opacity = "0";
    document.body.appendChild(temporary);
    temporary.select();
    const copied = document.execCommand("copy");
    temporary.remove();
    if (!copied) throw new Error("copy failed");
  }

  function scrollIntoFeedback() {
    const target =
      document.getElementById("secondary-result") ||
      document.getElementById("calls-result") ||
      document.getElementById("result") ||
      document.querySelector(".alert");
    target?.scrollIntoView({
      behavior: reducedMotion.matches ? "auto" : "smooth",
      block: "start",
    });
  }

  function flashCopyResult(button, ok, doneLabel) {
    const label = button.querySelector("[data-copy-label]");
    if (label && !label.dataset.copyIdle) {
      label.dataset.copyIdle = label.textContent || "";
    }
    const idleLabel = label?.dataset.copyIdle || "";
    button.classList.add(ok ? "is-copied" : "copy-failed");
    if (label) label.textContent = ok ? doneLabel : "Не удалось";
    window.setTimeout(() => {
      button.classList.remove("is-copied", "copy-failed");
      if (label) label.textContent = idleLabel;
    }, 1800);
  }

  function formPath(form) {
    try {
      return new URL(form.action).pathname;
    } catch (_error) {
      return "";
    }
  }

  const idleButtons = new WeakMap();

  function markPending(form) {
    const label = pendingLabels[formPath(form)];
    const button = form.querySelector('button[type="submit"]');
    if (!label || !button || idleButtons.has(button)) return;
    // Копия кнопки до изменений — восстанавливаем заменой узла, без
    // перезаписи innerHTML туда-обратно.
    idleButtons.set(button, button.cloneNode(true));
    button.setAttribute("aria-busy", "true");
    button.disabled = true;
    button.textContent = label;
  }

  function resetPending(form) {
    const button = form.querySelector('button[type="submit"]');
    if (!button) return;
    const idle = idleButtons.get(button);
    if (!idle) return;
    idleButtons.delete(button);
    button.replaceWith(idle);
  }

  function skeletonMarkup() {
    return (
      '<div class="result-skeleton" aria-hidden="true">' +
      '<div class="skeleton-line skeleton-heading"></div>' +
      '<div class="skeleton-grid">' +
      '<div class="skeleton-panel">' +
      '<div class="skeleton-line"></div><div class="skeleton-line"></div>' +
      '<div class="skeleton-line short"></div>' +
      "</div>" +
      '<div class="skeleton-panel">' +
      '<div class="skeleton-card"></div><div class="skeleton-card"></div>' +
      "</div></div></div>"
    );
  }

  let zoneBusy = false;
  const FETCH_TIMEOUT_MS = 45000;

  function showZoneAlert(zone, title, detail) {
    const alert = document.createElement("div");
    alert.className = "alert alert-error";
    alert.setAttribute("role", "alert");
    const strong = document.createElement("strong");
    strong.textContent = title;
    const span = document.createElement("span");
    span.textContent = detail;
    alert.append(strong, span);
    zone.replaceChildren(alert);
  }

  function announceResultStatus(zone) {
    // Компактный live-регион вместо озвучивания всей зоны результатов:
    // скринридер слышит короткий итог, а не сотни узлов разметки.
    const status = document.getElementById("result-status");
    if (!status) return;
    const linkCount = zone.querySelectorAll("[data-copy-link]").length;
    status.textContent = linkCount
      ? `Диагностика готова: ссылок — ${linkCount}.`
      : "Диагностика завершена без ссылок.";
  }

  async function submitViaFetch(form, zone) {
    zoneBusy = true;
    zone.setAttribute("aria-busy", "true");
    zone.innerHTML = skeletonMarkup();

    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
    let succeeded = false;
    try {
      const response = await fetch(form.getAttribute("action") || form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { "X-Requested-With": "XMLHttpRequest" },
        signal: controller.signal,
      });
      if (response.status === 403) {
        // Например, сервер перезапустили и токен формы устарел.
        showZoneAlert(
          zone,
          "Форма устарела",
          "Обновите страницу (F5) и отправьте заявку ещё раз.",
        );
        return;
      }
      if (!response.ok) {
        let detail = `Сервер ответил ошибкой ${response.status}.`;
        try {
          const data = await response.clone().json();
          if (data && data.detail) detail = String(data.detail);
        } catch (_error) {
          // HTML-ответ без JSON-детали — оставляем общий текст
        }
        showZoneAlert(zone, "Не удалось получить результат", detail);
        return;
      }
      const contentType = response.headers.get("content-type") || "";
      if (!contentType.includes("text/html")) {
        // Неожиданный формат ответа — отдаём форме обычную отправку.
        form.submit();
        return;
      }
      zone.innerHTML = await response.text();
      const caseId = zone.querySelector("[data-local-case]")?.dataset.localCase;
      const caseField = document.querySelector('#ticket-form [name="case_id"]');
      if (caseId && caseField) caseField.value = caseId;
      announceResultStatus(zone);
      succeeded = true;
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") {
        showZoneAlert(
          zone,
          "Превышено время ожидания",
          "Сервер не ответил. Попробуйте ещё раз или уменьшите объём заявки.",
        );
      } else {
        showZoneAlert(
          zone,
          "Сервер недоступен",
          "Проверьте, что l2tool запущен, и повторите отправку.",
        );
      }
    } finally {
      window.clearTimeout(timeout);
      zoneBusy = false;
      zone.removeAttribute("aria-busy");
      resetPending(form);
      if (succeeded) scrollIntoFeedback();
    }
  }

  let draftHint = null;
  let draftTimer = 0;

  function removeDraftHint() {
    draftHint?.remove();
    draftHint = null;
  }

  function saveDraft(field) {
    window.clearTimeout(draftTimer);
    draftTimer = window.setTimeout(() => {
      try {
        window.sessionStorage.setItem(draftKey, field.value);
      } catch (_error) {
        // Drafts are best-effort; storage may be unavailable.
      }
    }, 300);
  }

  function offerDraftRestore(field) {
    let draft = null;
    try {
      draft = window.sessionStorage.getItem(draftKey);
    } catch (_error) {
      return;
    }
    if (!draft || !draft.trim() || field.value) return;

    draftHint = document.createElement("div");
    draftHint.className = "draft-hint";
    const text = document.createElement("span");
    text.textContent = "В этой вкладке остался черновик заявки.";
    const restore = document.createElement("button");
    restore.type = "button";
    restore.textContent = "Восстановить";
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.textContent = "Скрыть";
    draftHint.append(text, restore, dismiss);
    field.closest("label")?.after(draftHint);

    restore.addEventListener("click", () => {
      field.value = draft;
      removeDraftHint();
      field.focus();
    });
    dismiss.addEventListener("click", removeDraftHint);
  }

  document.addEventListener("DOMContentLoaded", () => {
    applyTheme(preferredTheme());
    scrollIntoFeedback();

    const toggle = document.querySelector("[data-theme-toggle]");
    toggle?.addEventListener("click", () => {
      const nextTheme = root.dataset.theme === "dark" ? "light" : "dark";
      saveTheme(nextTheme);
      applyTheme(nextTheme);
    });

    const ticketField = document.querySelector(
      '.ticket-form textarea[name="ticket_text"]',
    );
    if (ticketField) {
      offerDraftRestore(ticketField);
      ticketField.addEventListener("input", () => {
        removeDraftHint();
        saveDraft(ticketField);
      });
    }

    // Файл скачивается без перезагрузки страницы: возвращаем кнопке
    // рабочее состояние при новом обращении к форме, выборе файла
    // или возврате на страницу. Слушатели делегированы — формы появляются
    // и в подгруженном XHR-фрагменте результатов.
    const downloadForm = (element) =>
      element.closest?.('form[action$="/batch"]') || null;
    document.addEventListener("focusin", (event) => {
      const form = downloadForm(event.target);
      if (form) resetPending(form);
    });
    document.addEventListener("change", (event) => {
      const form = downloadForm(event.target);
      if (form && event.target.type === "file") resetPending(form);
    });
    window.addEventListener("pageshow", () => {
      document
        .querySelectorAll('form[action$="/batch"]')
        .forEach(resetPending);
    });
  });

  document.addEventListener("click", async (event) => {
    const copyTargetButton = event.target.closest("[data-copy-target]");
    if (copyTargetButton) {
      const source = document.getElementById(copyTargetButton.dataset.copyTarget || "");
      if (!source) {
        flashCopyResult(copyTargetButton, false);
        return;
      }
      try {
        await copyText(source.textContent || "");
        flashCopyResult(copyTargetButton, true, "Скопировано");
      } catch (_error) {
        flashCopyResult(copyTargetButton, false);
      }
      return;
    }

    const copyAllButton = event.target.closest("[data-copy-all]");
    if (copyAllButton) {
      const scope = copyAllButton.closest(".links-panel") || document;
      const links = Array.from(scope.querySelectorAll("[data-copy-link]"))
        .map((element) => element.dataset.copyLink)
        .filter(Boolean);
      if (!links.length) {
        flashCopyResult(copyAllButton, false);
        return;
      }
      try {
        await copyText(links.join("\n"));
        flashCopyResult(copyAllButton, true, `Скопировано: ${links.length}`);
      } catch (_error) {
        flashCopyResult(copyAllButton, false);
      }
      return;
    }

    const button = event.target.closest("[data-copy-link], [data-copy-uuid]");
    if (!button) return;
    try {
      await copyText(button.dataset.copyUuid || button.dataset.copyLink || "");
      flashCopyResult(button, true, "Скопировано");
    } catch (_error) {
      flashCopyResult(button, false);
    }
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-prefill-call-uuid]");
    if (!button) return;
    const field = document.querySelector('.uuid-form [name="call_uuid"]');
    if (!field) return;
    field.value = button.dataset.prefillCallUuid;
    field.focus();
    field.scrollIntoView({ block: "center" });
  });

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.matches("[data-evidence-form]")) return;
    const area = form.closest("[data-link-evidence]");
    if (!area || !window.fetch) return;
    event.preventDefault();
    if (area.getAttribute("aria-busy") === "true") return;
    const button = form.querySelector('button[type="submit"]');
    const status = document.createElement("span");
    status.setAttribute("role", "status");
    status.textContent = form.elements.namedItem("action")?.value === "recommend"
      ? " Локальная модель готовит рекомендацию…"
      : " Сохраняю фрагмент…";
    form.append(status);
    area.setAttribute("aria-busy", "true");
    if (button) button.disabled = true;
    try {
      const response = await fetch(form.getAttribute("action"), {
        method: "POST",
        body: new FormData(form),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!(response.headers.get("content-type") || "").includes("text/html")) {
        throw new Error("unexpected response");
      }
      const fragment = document.createElement("template");
      fragment.innerHTML = await response.text();
      const replacement = fragment.content.firstElementChild;
      if (!replacement?.matches("[data-link-evidence]")) throw new Error("unexpected fragment");
      area.replaceWith(replacement);
    } catch {
      status.textContent = " Не удалось получить ответ. Обновите страницу и попробуйте ещё раз.";
    } finally {
      area.removeAttribute("aria-busy");
      if (button) button.disabled = false;
    }
  });

  document.addEventListener(
    "submit",
    (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement)) return;
      // Preserve the clicked button's case_decision in the native form submission.
      if (form.matches("[data-case-choice]")) return;
      const confirmName = event.submitter?.dataset.confirmDelete;
      if (
        confirmName !== undefined &&
        !window.confirm(`Удалить блок «${confirmName}»?`)
      ) {
        event.preventDefault();
        return;
      }
      const confirmMessage = form.dataset.confirm;
      if (confirmMessage !== undefined && !window.confirm(confirmMessage)) {
        event.preventDefault();
        return;
      }
      markPending(form);
      if (!fetchActions.has(formPath(form)) || !window.fetch) return;
      const zone = document.getElementById("result-zone");
      if (!zone) return;
      if (zoneBusy) {
        // Не смешиваем два параллельных запроса в одну зону результата.
        event.preventDefault();
        resetPending(form);
        return;
      }
      event.preventDefault();
      submitViaFetch(form, zone);
    },
    true,
  );

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !(event.ctrlKey || event.metaKey)) return;
    const field = event.target;
    if (!(field instanceof HTMLTextAreaElement)) return;
    // Ctrl+Enter отправляет формы диагностики, а не любой textarea страницы
    const form = field.form;
    const isDiagnosticForm =
      form &&
      (form.classList.contains("ticket-form") || form.classList.contains("calls-form"));
    if (!isDiagnosticForm) return;
    event.preventDefault();
    form.requestSubmit();
  });

  systemTheme.addEventListener?.("change", (event) => {
    if (!storedTheme()) applyTheme(event.matches ? "dark" : "light");
  });
})();
