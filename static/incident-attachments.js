(() => {
  const maxFile = 1024 * 1024;
  const maxImage = 5 * maxFile;
  const maxExcerpt = 1024 * 1024;

  document.querySelectorAll("[data-incident-paste]").forEach((button) => {
    if (typeof DataTransfer !== "function") return;
    button.hidden = false;
    const field = button.form.querySelector("[data-incident-image]");
    const status = button.form.querySelector("[data-incident-paste-status]");
    button.addEventListener("paste", (event) => {
      const screenshot = Array.from(event.clipboardData?.files || []).find(
        (file) => ["image/png", "image/jpeg", "image/webp"].includes(file.type),
      );
      if (!screenshot) {
        status.textContent = "В буфере нет скрина в поддерживаемом формате.";
        return;
      }
      event.preventDefault();
      if (screenshot.size > maxImage) {
        status.textContent = "Скрин больше 5 МиБ.";
        return;
      }
      const transfer = new DataTransfer();
      transfer.items.add(screenshot);
      field.files = transfer.files;
      status.textContent = "Скрин выбран. Нажмите «Сохранить скрин».";
    });
  });

  document.querySelectorAll("[data-incident-log-picker]").forEach((picker) => {
    picker.hidden = false;
    const field = picker.querySelector("[data-incident-log-file]");
    const preview = picker.querySelector("[data-incident-log-preview]");
    const previewWrap = picker.querySelector("[data-incident-preview-wrap]");
    const button = picker.querySelector("[data-incident-select-log]");
    const status = picker.querySelector("[data-incident-log-status]");
    const excerpt = picker.closest("form").querySelector('[name="excerpt"]');

    field.addEventListener("change", async () => {
      const file = field.files?.[0];
      preview.value = "";
      previewWrap.hidden = true;
      button.hidden = true;
      status.textContent = "";
      if (!file) return;
      if (file.size > maxFile) {
        status.textContent = "Файл больше 1 МиБ. Скопируйте нужные строки в поле ниже.";
        return;
      }
      try {
        const text = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
        if (field.files?.[0] !== file) return;
        if (text.includes("\0")) throw new Error("not text");
        preview.value = text;
        previewWrap.hidden = false;
        button.hidden = false;
      } catch {
        if (field.files?.[0] !== file) return;
        status.textContent = "Не удалось прочитать файл как UTF-8. Вставьте фрагмент вручную.";
      }
    });

    button.addEventListener("click", () => {
      const selected = preview.value.slice(preview.selectionStart, preview.selectionEnd);
      if (!selected.trim()) {
        status.textContent = "Сначала выделите нужные строки.";
      } else if (new TextEncoder().encode(selected).length > maxExcerpt) {
        status.textContent = "Выделите фрагмент до 1 МиБ.";
      } else {
        excerpt.value = selected;
        status.textContent = "Фрагмент перенесён в поле. Проверьте его перед сохранением.";
      }
    });
  });
})();
