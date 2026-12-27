/* Chronological view of explicitly requested originals. No storage or export. */
(() => {
  const keys = ["logdate", "@timestamp", "timestamp", "time", "datetime", "event_time", "ts"];

  // Recognise the date separately from its zone. Never use the browser's local zone.
  const months = "jan feb mar apr may jun jul aug sep oct nov dec".split(" ");
  function dateOf(value) {
    const match = /(?:^|[^0-9])(?:(\d{4}-\d\d-\d\d)|(\d\d\.\d\d\.\d{4})|(?:(\d{1,2}) ([a-z]{3})|([a-z]{3}) (\d{1,2})), (\d{4}))[T ](?:@ )?(\d\d:\d\d:\d\d)(?:[.,](\d{1,9}))?(?![\d.,]\d)(?: *(Z|[+-]\d\d:?\d\d)(?!\d))?/i.exec(value);
    if (!match) return {};
    const [, iso, local, dayFirst, monthLast, monthFirst, dayLast, year, time, fraction = "", zone] = match;
    const date = iso || local?.split(".").reverse().join("-") ||
      year + "-" + String(months.indexOf((monthLast || monthFirst).toLowerCase()) + 1).padStart(2, "0") + "-" + (dayFirst || dayLast).padStart(2, "0");
    const wall = date + "T" + time;
    const instant = Date.parse(wall + (zone || "Z"));
    if (!Number.isFinite(instant) || time.startsWith("24:") ||
        new Date(date).toISOString().slice(0, 10) !== date) return {};
    const nanos = "." + fraction.padEnd(9, "0");
    if (!zone) return { localTime: wall + nanos };
    return { stamp: new Date(instant).toISOString().slice(0, 19) + nanos };
  }

  function order(events, offset = "") {
    for (const event of events) {
      if (event.localTime) {
        const wall = event.localTime;
        event.stamp = offset === "" ? "" :
          new Date(Date.parse(wall.slice(0, 19) + "Z") - Number(offset) * 3600000)
            .toISOString().slice(0, 19) + wall.slice(19);
      }
    }
    return events.sort(compare);
  }

  function describe(read) {
    const value = key => {
      const field = read(key);
      if (field == null || typeof field === "object") return "";
      const text = String(field).trim();
      return text === "-" ? "" : text;
    };
    const operation = value("operation_id") || value("event_type");
    const summary = value("message") || [
      ["response.calls", "Звонков"], ["response.total", "Всего"],
      ["request.offset", "Смещение"], ["event_unchanged", "Без изменений"],
      ["call_id", "Call ID"], ["request_id", "Request ID"]
    ].flatMap(([key, title]) => value(key) ? [title + " " + value(key)] : []).join(" · ");
    return { operation, summary };
  }

  function jsonEvent(row) {
    const fields = row?._source ?? row;
    const key = ["logDate", ...keys].find(k => fields?.[k] != null);
    return { ...dateOf(fields?.[key]), ...describe(k => fields?.[k]), text: JSON.stringify(row) };
  }

  // OpenSearch exports may contain embedded separators, newlines and escaped quotes.
  function* csvRows(text, delimiter) {
    let row = [], field = "", quoted = false;
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      if (ch === '"') {
        if (quoted && text[i+1] === '"') { field += '"'; i++; }
        else quoted = !quoted;
      } else if (quoted) field += ch;
      else if (ch === delimiter) { row.push(field); field = ""; }
      else if (ch === "\n") {
        row.push(field);
        if (row.length > 1 || field) yield row;
        row = [];
        field = "";
      } else field += ch;
    }
    if (quoted) throw new Error("csv");
    if (row.length || field) yield [...row, field];
  }

  function* parse(text, format) {
    text = text.replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
    if (/^\s*[\[{]/.test(text)) {
      let obj;
      try { obj = JSON.parse(text); } catch { /* JSON lines or text */ }
      if (obj) {
        const records = obj.hits?.hits ?? obj;
        for (const row of Array.isArray(records) ? records : [records]) yield jsonEvent(row);
        return;
      }
    }
    const header = text.split("\n", 1)[0].toLowerCase();
    if (format === "csv" || /(^|[,;\t])"?(?:@?timestamp|logdate)"?(?:[,;\t]|$)/.test(header)) {
      const rows = csvRows(text, header.match(/[,;\t]/)?.[0] || ",");
      const names = rows.next().value?.map(name => name.trim().toLowerCase()) ?? [];
      const key = keys.find(k => names.includes(k));
      if (key) {
        const col = names.indexOf(key);
        const positions = new Map(names.map((name, i) => [name, i]));
        for (const row of rows) {
          const info = describe(k => row[positions.get(k)]);
          yield { ...dateOf(row[col]), ...info, text: row.join("  ·  ") };
        }
        return;
      }
    }
    for (const line of text.split("\n")) {
      if (!line.trim()) continue;
      if (line.trimStart().startsWith("{")) {
        try { yield jsonEvent(JSON.parse(line)); continue; } catch { /* plain text */ }
      }
      yield { ...dateOf(line), text: line };
    }
  }

  function compare(a, b) {
    // Absolute and floating timestamps form two independent chronologies.
    if (!!a.stamp !== !!b.stamp) return a.stamp ? -1 : 1;
    const left = a.stamp || a.localTime || "~", right = b.stamp || b.localTime || "~";
    return left < right ? -1 : left > right ? 1 : (a.index ?? 0) - (b.index ?? 0);
  }
  if (typeof document === "undefined") {
    module.exports = {parse, order};
    return;
  }

  const panel = document.querySelector("#case-logs");
  if (!panel) return;
  const get = name => panel.querySelector("[data-timeline-" + name + "]");
  const timeline = panel.querySelector("[data-timeline]");
  const open = get("open"), close = get("close"), files = get("files");
  const search = get("search"), source = get("source"), status = get("status");
  const list = get("events"), prev = get("prev"), next = get("next");
  const size = 50;
  let events = [], request = null, page = 0;
  const offset = get("offset");
  for (let h = -12; h <= 14; h++) {
    const title = "UTC" + (h ? (h > 0 ? "+" : "") + h : "") + (h === 3 ? " (МСК)" : "");
    offset.add(new Option(title, String(h)));
  }
  open.hidden = false;

  function reset() {
    request?.abort();
    request = null;
    events = [];
    list.replaceChildren();
    get("clock").textContent = "";
    source.replaceChildren();
    search.value = offset.value = "";
    offset.parentElement.hidden = true;
    get("pages").hidden = timeline.hidden = true;
    files.hidden = false;
    page = 0;
  }

  function render() {
    if (search.disabled) return;
    const query = search.value.toLowerCase();
    const timeQuery = query.replace("t", " ");
    const matches = events.filter(e => (!source.value || e.source === source.value) &&
      (!query || e.text.toLowerCase().includes(query) || (e.stamp || e.localTime || "").replace("T", " ").includes(timeQuery)));
    const start = page * size;
    const fragment = document.createDocumentFragment();
    const floating = !offset.parentElement.hidden && offset.value === "";
    get("clock").textContent = floating
      ? "Часовой пояс не выбран. Время выгрузки отсортировано отдельно от UTC."
      : "Время в UTC";
    for (const event of matches.slice(start, start + size)) {
      const row = document.createElement("tr");
      row.dataset.zone = event.stamp ? "utc" : event.localTime ? "local" : "unknown";
      const when = event.stamp || event.localTime;
      const column = row.insertCell();
      if (when) {
        const time = document.createElement("time");
        time.dateTime = when + (event.stamp ? "Z" : "");
        time.textContent = when.replace("T", " ").replace(/(\.\d{3}\d*?)0+$/, "$1");
        column.append(time);
        if (floating) {
          const tag = document.createElement("small");
          tag.textContent = event.stamp ? "UTC" : "Выгрузка";
          column.append(tag);
        }
      } else column.textContent = "Без времени";
      const link = document.createElement("a");
      link.textContent = event.source;
      link.href = "#" + event.entry.id;
      link.title = "Открыть лог · " + event.label;
      link.addEventListener("click", () => {
        reset();
        event.entry.open = true;
        event.entry.querySelector("summary").focus();
      });
      const message = document.createElement("code");
      message.textContent = event.text;
      row.insertCell().append(link);
      row.insertCell().textContent = event.operation || "—";
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      const brief = event.summary || event.text;
      summary.textContent = brief.length > 150 ? brief.slice(0, 150) + "…" : brief;
      details.append(summary, message);
      row.insertCell().append(details);
      fragment.append(row);
    }
    list.replaceChildren(fragment);
    get("scroll").scrollTop = 0;
    status.textContent = matches.length
      ? `События ${start + 1}–${Math.min(start + size, matches.length)} из ${matches.length} · от ранних к поздним`
      : "Подходящих событий нет.";
    get("pages").hidden = matches.length <= size;
    prev.disabled = page === 0;
    next.disabled = start + size >= matches.length;
  }

  open.addEventListener("click", async () => {
    const entries = [...files.querySelectorAll("[data-log-item]:not([hidden])")];
    const controller = new AbortController();
    request = controller;
    files.hidden = true;
    timeline.hidden = false;
    search.disabled = source.disabled = true;
    close.focus();
    status.textContent = "Читаем оригиналы…";
    let bytes = 0;
    const sources = new Set();
    try {
      for (const entry of entries) {
        const response = await fetch(entry.querySelector("[data-log-original]").href, {
          cache: "no-store", redirect: "error", signal: controller.signal,
        });
        if (response.status !== 200 || !/^text\/plain\b/i.test(response.headers.get("content-type"))) {
          throw new Error("load");
        }
        const buffer = await response.arrayBuffer();
        if (controller.signal.aborted) return;
        bytes += buffer.byteLength;
        if (bytes > 16 * 1024 * 1024) throw new Error("limit");
        const label = entry.querySelector("[data-log-label]").textContent;
        const origin = entry.dataset.source || label;
        sources.add(origin);
        const format = entry.querySelector("[data-log-view]").dataset.format;
        for (const event of parse(new TextDecoder().decode(buffer), format)) {
          if (events.length >= 100000) throw new Error("limit");
          events.push({ ...event, index: events.length, source: origin, label, entry });
          if (events.length % 2000 === 0) {
            await new Promise(resolve => setTimeout(resolve, 0));
            if (controller.signal.aborted) return;
          }
        }
      }
      if (controller.signal.aborted) return;
      order(events);
      offset.parentElement.hidden = !events.some(e => e.localTime);
      source.add(new Option("Все выбранные источники", ""));
      for (const name of sources) source.add(new Option(name, name));
      search.disabled = source.disabled = false;
      render();
    } catch (error) {
      if (controller.signal.aborted) return;
      events = [];
      status.textContent = error.message === "limit"
        ? "Больше 16 МиБ или 100 000 событий. Отберите меньше логов в списке."
        : "Не удалось построить полную хронологию. Проверьте оригиналы и повторите.";
    }
  });
  close.addEventListener("click", () => { reset(); open.focus(); });
  window.addEventListener("pagehide", reset);
  window.addEventListener("hashchange", () => {
    if (!timeline.hidden && /^#case-log-\d+$/.test(location.hash)) reset();
  });
  search.addEventListener("input", () => { page = 0; render(); });
  offset.addEventListener("change", () => { order(events, offset.value); page = 0; render(); });
  source.addEventListener("change", () => { page = 0; render(); });
  prev.addEventListener("click", () => { page--; render(); });
  next.addEventListener("click", () => { page++; render(); });
})();
