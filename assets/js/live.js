/*
 * Live game screens: the few things htmx attributes cannot do under a CSP without eval.
 *
 * - A failed request (no network, timeout, server error) shows a red banner with a retry. The
 *   retry sends the same request again, with the same idempotency key, so an action that did
 *   reach the server is not recorded twice.
 * - Entry marks ("Принять", "Снять отметку") go through a queue, one request at a time in the
 *   order of the taps, so the organizer can go down the list without waiting. A tap without an
 *   answer, or that met a server error, is kept, its button disabled, until "Повторить" sends it
 *   again with its own key; one the server refused is dropped, with a toast. Until then
 *   every other action on that player is stopped with a hint: sent first, it would be overridden
 *   by the older tap.
 * - The periodic refresh (board, structure editor) is skipped while the banner is up or a sheet
 *   is open; it is skipped, and its answer dropped, only when it would replace the field in use
 *   or a structure editor row being saved. While only entry marks wait for "Повторить" it goes
 *   on; an answer that an entry mark has overtaken is dropped. Nothing else holds it back.
 * - The structure editor saves a row when focus leaves it (or the page is hidden), never while
 *   its fields are typed in; Enter ("Далее") goes to the next field, then the next row; the big
 *   blind follows the small one (twice it) until it is typed by hand; a row just added gets the
 *   focus. Every save carries its own key; an answer never replaces a row changed since it was
 *   sent; a row refused while focus is in it, or whose save failed, is marked unsaved until a
 *   save of that row succeeds.
 * - Quick amount buttons fill an input; the bottom sheet closes on its backdrop, "×" or Escape.
 * - The exit sheet: "Фишек больше" opens the chips field with the chips of the cash given out; it
 *   follows that amount until it is typed by hand or a quick amount is taken, and again once
 *   it is cleared.
 * - The blind timer on the board counts its seconds down from what the server rendered and
 *   refreshes the board when the level runs out.
 * - The start form hides the blind timer field while "Кэш" is chosen (a tournament-only field);
 *   without this script it stays visible and the server ignores it for cash.
 * - "Поделиться табло" opens the phone's share sheet with the display link (Web Share API);
 *   without it, the link is copied and a toast says so.
 * - A toast goes away on "×", on Escape while focus is inside it, on a sideways swipe and at the
 *   end of its fade. Each removes the element, so it never catches a tap afterwards. A drag that
 *   starts on a toast never clicks "отменить" or whatever lies under it.
 */
(() => {
  "use strict";

  let failed = null;

  const banner = () => document.getElementById("conn-error");
  const sheet = () => document.getElementById("sheet");

  const isPoll = (elt) => elt?.hasAttribute("data-poll") === true;

  function showBanner(text) {
    const line = banner().querySelector("[data-conn-text]");
    if (line.textContent !== text) {
      line.textContent = text; // an alert: the same text again would be read out again
    }
    banner().hidden = false;
  }

  function showError(detail, text) {
    const config = detail.requestConfig;
    if (isTap(config) || (isPoll(config?.elt) && keptTaps().length > 0)) {
      return; // the queue reports its own taps; a failed poll never takes the retry from them
    }
    failed = config
      ? {
          verb: config.verb,
          path: config.path,
          source: config.elt,
          target: config.target,
          swap: detail.etc?.swapOverride ?? config.elt.getAttribute("hx-swap") ?? undefined,
          values: Object.fromEntries(config.formData || []),
        }
      : null;
    showBanner(text);
  }

  const NO_ANSWER =
    "Нет связи с сервером. Нажмите «Повторить»: дважды действие не запишется.";

  function statusText(status) {
    return status === 403
      ? "Нет прав на это действие. Войдите как организатор."
      : `Ошибка сервера (${status}). Действие не записано.`;
  }

  document.addEventListener("htmx:sendError", (event) => showError(event.detail, NO_ANSWER));
  document.addEventListener("htmx:timeout", (event) => showError(event.detail, NO_ANSWER));
  document.addEventListener("htmx:responseError", (event) => {
    showError(event.detail, statusText(event.detail.xhr.status));
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    if (!isTap(event.detail.requestConfig) && event.detail.successful) {
      failed = null;
      refreshBanner();
    }
  });

  // Entry marks: a tap on a form[data-paid-tap] becomes an entry in this queue, which does not
  // depend on the page: the board may be swapped while the tap waits, so the request is sent from
  // the body, and the buttons of queued taps are disabled again after every swap.
  //
  // - One request at a time, in order. The server locks the game row anyway, and the answers
  //   (the row and the totals) then arrive in the order they were recorded.
  // - Recorded, or refused with a toast (2xx): the tap leaves the queue. No answer: it and all
  //   after it are kept, nothing more is sent. A server error (5xx): only that tap is kept, so one
  //   that always fails never blocks the others. "Повторить" sends the kept ones again.
  // - Refused outright (4xx): sending it again would never help, so it leaves the queue too, and
  //   the board is fetched again. Refusals are told once the queue is through: the answer to the
  //   next tap would replace the toast at once.
  const TAP_FORM = "form[data-paid-tap]";
  let taps = []; // { path, target, swap, values, player, kept, status }: no status, no answer
  let sending = null; // the tap in flight: { key, status, leaving, crashed }
  let sentTaps = 0; // how many went out so far: a poll older than the last one is stale
  let pumping = null; // the running drain(), so that there is never a second one

  const keptTaps = () => taps.filter((tap) => tap.kept);

  function isTap(config) {
    return (
      sending !== null &&
      config?.elt === document.body &&
      config.formData.get("key") === sending.key
    );
  }

  // Up while taps are kept, whatever else succeeds; down when nothing waits for a retry.
  function refreshBanner() {
    const kept = keptTaps();
    if (kept.length > 0) {
      showBanner(kept.some((tap) => !tap.status) ? NO_ANSWER : statusText(kept[0].status));
    } else if (!failed) {
      banner().hidden = true;
    }
  }

  // A button is disabled exactly while its tap is queued, on whatever copy of the board.
  function syncTapButtons() {
    for (const form of document.querySelectorAll(TAP_FORM)) {
      const path = form.getAttribute("hx-post");
      const result = form.elements.result.value;
      form.querySelector("button").disabled = taps.some(
        (tap) => tap.path === path && tap.values.result === result,
      );
    }
  }

  // The player a form acts on (a result's pk): its "result" field, or data-result on a form that
  // has none (the undo in a toast, the cash exit).
  const resultOf = (form) => form.dataset.result ?? form.elements?.result?.value;

  // The queued tap on the same player, if any.
  function tapBefore(form) {
    const result = resultOf(form);
    return result ? taps.find((tap) => tap.values.result === result) : undefined;
  }

  document.addEventListener("htmx:confirm", (event) => {
    const { elt: form, path, verb } = event.detail;
    if (verb === "get" || !form.matches("form")) {
      return;
    }
    const isMark = form.matches(TAP_FORM);
    const before = tapBefore(form);
    if (before && !(isMark && before.path === path)) {
      event.preventDefault(); // never sent: the older tap would come after it
      if (sheet().contains(form)) {
        closeSheet(); // its backdrop covers the board, and the sheet holds back the polls
      }
      toast(
        before.kept
          ? "Отметка этого игрока ещё не отправлена. Сначала нажмите «Повторить»."
          : "Отметка этого игрока ещё отправляется. Подождите немного.",
        true,
      );
      return;
    }
    if (!isMark) {
      return;
    }
    event.preventDefault(); // the queue sends it, not htmx
    const values = Object.fromEntries(new FormData(form));
    if (!before) {
      taps.push({
        path,
        target: form.getAttribute("hx-target"),
        swap: form.getAttribute("hx-swap"),
        values,
        player: form.dataset.player,
        kept: false,
      });
    }
    syncTapButtons();
    pump();
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    const { requestConfig, xhr } = event.detail;
    if (isTap(requestConfig)) {
      sending.status = xhr.status; // 0: no answer
      sending.leaving = xhr.getResponseHeader("HX-Redirect") !== null;
    }
  });

  // htmx failed while handling an answer: its promise never settles then.
  document.addEventListener("htmx:onLoadError", (event) => {
    if (isTap(event.detail.requestConfig)) {
      sending.status = event.detail.xhr.status;
      sending.crashed();
    }
  });

  // Send one tap and wait for its outcome. Whatever happens, nothing is in flight afterwards.
  async function send(tap) {
    const current = { key: tap.values.key, status: 0, leaving: false };
    const crashed = new Promise((resolve) => {
      current.crashed = resolve;
    });
    sending = current;
    sentTaps += 1;
    const { path, target, swap, values } = tap;
    try {
      const answered = htmx.ajax("POST", path, { source: document.body, target, swap, values });
      await Promise.race([answered, crashed]);
    } catch {
      // No answer, or never sent: the status says which taps to keep.
    } finally {
      sending = null;
    }
    return current;
  }

  const REFUSED = {
    403: "нет доступа. Обновите страницу или войдите заново.",
    404: "этой игры больше нет.",
  };

  function refusalText({ player, status }) {
    const reason = REFUSED[status] ?? `сервер отклонил запрос (${status}).`;
    return `Отметка ${player} не принята: ${reason}`;
  }

  // Bring the board the server has now. It is the board's own poll, so it gives way to the same
  // things (an open sheet, a field in use, a newer tap). True when the new board is in.
  async function refreshBoard() {
    const board = document.getElementById("board");
    if (!board) {
      return false;
    }
    try {
      await htmx.ajax("GET", board.getAttribute("hx-get"), {
        source: board,
        target: board,
        swap: "outerHTML",
      });
    } catch {
      // No answer, or an error: the banner says so, as for any poll.
    }
    return !board.isConnected;
  }

  // What the server refused while the queue ran: texts (its own toasts) and taps (4xx).
  async function reportRefusals(texts, refused) {
    if (refused.length > 0) {
      const open = sheet().querySelector(TAP_FORM);
      if (open && refused.some((tap) => tap.values.result === resultOf(open))) {
        closeSheet(); // the refused tap came from it, and it would hold the board back
      }
      toast([...texts, ...refused.map(refusalText)].join(" "), true); // at once, whatever comes
      if (await refreshBoard()) {
        toast([...texts, ...refused.map(refusalText), "Доска обновлена."].join(" "), true);
      }
    } else if (texts.length > 0 && !document.querySelector("#toast .toast-warn")) {
      toast(texts.join(" "), true);
    }
  }

  async function drain() {
    const texts = [];
    const refused = [];
    let tap = taps.find((each) => !each.kept);
    while (tap) {
      const { status, leaving } = await send(tap);
      tap.status = status;
      if (leaving) {
        taps = []; // the game is over, or the session is: the page is being left
      } else if (status >= 200 && status < 300) {
        taps = taps.filter((each) => each !== tap);
        const refusal = document.querySelector("#toast .toast-warn .toast-text");
        if (refusal) {
          texts.push(refusal.textContent); // every answer brings its own toast: this is its
        }
      } else if (status >= 400 && status < 500) {
        taps = taps.filter((each) => each !== tap);
        refused.push(tap);
      } else if (status === 0) {
        for (const each of taps) {
          each.kept = true;
        }
      } else {
        tap.kept = true;
      }
      if (isPoll(failed?.source)) {
        failed = null; // the connection is back, or the kept taps are what to retry
      }
      syncTapButtons();
      tap = taps.find((each) => !each.kept);
    }
    refreshBanner();
    return [texts, refused];
  }

  function pump() {
    pumping ??= drain().then(([texts, refused]) => {
      pumping = null; // first: a tap during the refresh starts the queue again
      reportRefusals(texts, refused);
    });
    return pumping;
  }

  // The kept taps first, in order, then the other failed request if there is one.
  async function retry() {
    banner().hidden = true;
    const other = failed;
    const sourceGone = !other?.source.isConnected;
    if (taps.length > 0) {
      for (const tap of taps) {
        tap.kept = false;
      }
      await pump();
      const offline = taps.some((tap) => !tap.status);
      // Nothing else to send, or not now (the banner is up again); a reload (below) would lose
      // the taps still kept. An action on a player whose own tap is still kept waits for it.
      if (
        !other ||
        failed !== other ||
        offline ||
        (sourceGone && taps.length > 0) ||
        tapBefore(other.source)
      ) {
        return;
      }
    }
    if (sourceGone) {
      window.location.reload();
      return;
    }
    const { verb, path, source, target, swap, values } = other;
    failed = null;
    // The answers to the taps may have replaced the button of the other request (the bar): then
    // the banner, which is never swapped, sends it.
    htmx.ajax(verb, path, {
      source: source.isConnected ? source : banner(),
      target: target.isConnected ? target : `#${target.id}`,
      swap,
      values,
    }).catch(() => {}); // failed again: the events above have put the banner back
  }

  const LEVEL_FORM = "form[data-level-form]";

  // What a poll (the board, the structure editor) must not replace: the field in use, a structure
  // editor row whose save is on its way (bounded by the htmx timeout, 10 s in the htmx-config
  // meta), or a row marked unsaved (it holds what the server does not have). Only inside the
  // poll's own target: anything else on the page never holds it back. A row typed in and left
  // has already been sent (on focusout, or when the page is hidden), so it holds nothing back.
  function pollWouldReplaceWork(target) {
    if (!target) {
      return false;
    }
    const active = document.activeElement;
    if (active?.matches("input, textarea, select") && target.contains(active)) {
      return true;
    }
    return target.querySelector(`${LEVEL_FORM}.htmx-request, .blinds-row-unsaved`) !== null;
  }

  document.addEventListener("htmx:beforeRequest", (event) => {
    const { elt, target } = event.detail;
    if (!isPoll(elt)) {
      return;
    }
    // Kept entry marks alone do not hold the board back: they live in the queue, not on it.
    const errorUp = !banner().hidden && (failed !== null || keptTaps().length === 0);
    if (
      errorUp ||
      sending !== null ||
      sheet().childElementCount > 0 ||
      pollWouldReplaceWork(target ?? elt)
    ) {
      event.preventDefault();
      return;
    }
    event.detail.requestConfig.sentTaps = sentTaps;
  });

  // The poll answered after the organizer started typing there, or after an entry mark went out
  // (it may show the row as it was before): keep the page as it is, the next poll brings the
  // news. (detail.elt is the target here; the poll is the element that sent it.)
  document.addEventListener("htmx:beforeSwap", (event) => {
    const config = event.detail.requestConfig;
    if (!isPoll(config?.elt)) {
      return;
    }
    if (config.sentTaps !== sentTaps || pollWouldReplaceWork(event.detail.target)) {
      event.detail.shouldSwap = false;
    }
  });

  // The structure editor (live/_blinds_row.html). A row is one form, posted ("level-save") when
  // focus leaves it or the page is hidden, never while its fields are typed in. htmx runs one save
  // per row at a time and queues the next one, which reads the row as it is when it goes out.
  //
  // - Every save goes out with a fresh idempotency key (one key, one payload); only "Повторить"
  //   after a failure resends a payload, with its own key.
  // - The answer (the row, out of band) replaces the row only if the row still holds what was
  //   sent and focus is not in it. A row changed since is kept: its newer save follows.
  // - A row kept as typed after a refusal, and a row whose save failed (no answer, timeout,
  //   server error), is marked unsaved until a save of that row succeeds.
  const SAVED_FIELDS = ["small", "big", "minutes"];

  function newKey() {
    // A UUID v4; crypto.randomUUID needs a secure context, getRandomValues does not.
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  // What a row's fields say, to compare with what its save sent.
  function rowValues(data) {
    return SAVED_FIELDS.map((name) => data.get(name) ?? "").join("|");
  }

  document.addEventListener("input", (event) => {
    const field = event.target;
    const form = field.form;
    if (form?.matches(LEVEL_FORM)) {
      form.dataset.dirty = "";
    }
    if (field.dataset.big) {
      const big = document.getElementById(field.dataset.big);
      if (big && !("manual" in big.dataset)) {
        big.value = field.value === "" ? "" : String(Number(field.value) * 2);
      }
    } else if (field.matches?.("input[name=big]")) {
      // Typed by hand (or rendered so, live/_blinds_row.html): the small blind no longer moves
      // it. Cleared: it follows again.
      if (field.value === "") {
        delete field.dataset.manual;
      } else {
        field.dataset.manual = "";
      }
    }
  });

  // The exit sheet. Closed, the chips field is disabled and not posted: the server counts the
  // chips from the cash. Open, it follows the cash until the stack is typed by hand.
  const exitChips = (form) => form.querySelector('input[name="chips"]');

  function followPaid(form) {
    const paid = form.querySelector('input[name="paid"]').value;
    exitChips(form).value = /^\d+$/.test(paid)
      ? String(Number(paid) * Number(form.dataset.rate))
      : "";
  }

  function openChips(button) {
    const form = button.closest("[data-exit-form]");
    const chips = exitChips(form);
    button.hidden = true;
    form.querySelector("[data-exit-chips]").hidden = false;
    chips.disabled = false;
    followPaid(form);
    chips.focus();
    chips.select();
    htmx.trigger(chips, "chips-open"); // its own event: "input" would mean typed by hand
  }

  document.addEventListener("input", (event) => {
    const field = event.target;
    const form = field.form;
    if (!form?.matches("[data-exit-form]")) {
      return;
    }
    const chips = exitChips(form);
    if (field === chips) {
      const typed = chips.value !== "";
      chips.toggleAttribute("data-manual", typed);
      if (!typed) {
        followPaid(form); // cleared: follows the cash again, at once
        chips.select(); // the next digit replaces it, so a stack can still be retyped
      }
    } else if (!chips.disabled && !("manual" in chips.dataset)) {
      followPaid(form);
    }
  });

  // Before htmx sees the event (capture): the row is no longer unsaved work, and the save gets
  // its own key.
  document.addEventListener(
    "level-save",
    (event) => {
      const form = event.target;
      delete form.dataset.dirty;
      form.querySelector('input[name="key"]').value = newKey();
    },
    true,
  );

  // The values this save carries (also a resend by "Повторить", which may carry older ones).
  document.addEventListener("htmx:configRequest", (event) => {
    const form = event.detail.elt;
    if (form.matches?.(LEVEL_FORM)) {
      form.sentValues = rowValues(event.detail.formData);
    }
  });

  document.addEventListener("focusout", (event) => {
    const form = event.target.form;
    if (!form?.matches(LEVEL_FORM) || !("dirty" in form.dataset)) {
      return;
    }
    if (event.relatedTarget?.form === form) {
      return; // still in the same row
    }
    htmx.trigger(form, "level-save");
  });

  // The phone locked or the tab went to the background with a row typed in: send it now.
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "hidden") {
      return;
    }
    for (const form of document.querySelectorAll(`${LEVEL_FORM}[data-dirty]`)) {
      htmx.trigger(form, "level-save");
    }
  });

  function markUnsaved(row, message) {
    row.classList.toggle("blinds-row-unsaved", message !== null);
    let note = row.querySelector(".blinds-unsaved-note");
    if (message === null) {
      note?.remove();
      return;
    }
    if (!note) {
      note = document.createElement("p");
      note.className = "blinds-unsaved-note";
      row.append(note);
    }
    note.textContent = `Не сохранено: ${message}`;
  }

  // A save that got no usable answer: its row, whatever the shared banner does later.
  function markFailed(event, message) {
    if (event.target.matches?.(LEVEL_FORM)) {
      markUnsaved(event.target.closest(".blinds-row"), message);
    }
  }

  document.addEventListener("htmx:sendError", (event) => markFailed(event, "нет связи"));
  document.addEventListener("htmx:timeout", (event) => markFailed(event, "нет связи"));
  document.addEventListener("htmx:responseError", (event) => markFailed(event, "ошибка сервера"));

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !event.target.form?.matches(LEVEL_FORM)) {
      return;
    }
    event.preventDefault(); // never a native submit (a break row has a single field)
    const fields = [...document.querySelectorAll(`${LEVEL_FORM} input:not([type=hidden])`)];
    const next = fields[fields.indexOf(event.target) + 1];
    if (next) {
      next.focus({ preventScroll: true });
      next.scrollIntoView({ block: "nearest" });
    } else {
      event.target.blur(); // the last row: saves it and closes the keypad
    }
  });

  document.addEventListener("htmx:oobBeforeSwap", (event) => {
    const row = event.detail.target;
    const form = row.querySelector?.(LEVEL_FORM);
    if (!row.matches?.(".blinds-row") || !form) {
      return;
    }
    if (form.sentValues !== undefined && rowValues(new FormData(form)) !== form.sentValues) {
      event.detail.shouldSwap = false; // changed since it was sent: the newer save decides
      return;
    }
    if (row.contains(document.activeElement)) {
      event.detail.shouldSwap = false;
      const answer = event.detail.fragment.querySelector(".blinds-row");
      markUnsaved(row, answer?.getAttribute("data-save-refused") ?? null);
    }
  });

  // "+ Уровень" / "+ Перерыв": the new row's first field, scrolled only as far as needed.
  document.addEventListener("htmx:afterSettle", () => {
    const form = document.querySelector(`${LEVEL_FORM}[data-focus-new]`);
    if (!form) {
      return;
    }
    delete form.dataset.focusNew;
    const field = form.querySelector("input:not([type=hidden])");
    field.focus({ preventScroll: true });
    field.scrollIntoView({ block: "nearest" });
  });

  // A swapped-in board or sheet, and a page the browser restored with its old button states.
  document.addEventListener("htmx:afterSwap", syncTapButtons);
  window.addEventListener("pageshow", syncTapButtons);

  function closeSheet() {
    sheet().replaceChildren();
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (target.closest("[data-retry]")) {
      retry();
    } else if (target.closest("[data-close-sheet]")) {
      closeSheet();
    } else if (target.closest("[data-open-chips]")) {
      openChips(target.closest("[data-open-chips]"));
    } else if (target.closest("[data-fill]")) {
      const button = target.closest("[data-fill]");
      const input = document.querySelector(button.dataset.fill);
      if (input) {
        // A quick amount is cash for the stack on screen: the chips stay as they are.
        const form = input.closest("[data-exit-form]");
        if (form) {
          exitChips(form).dataset.manual = "";
        }
        input.value = button.dataset.value;
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") {
      return;
    }
    const box = document.activeElement?.closest(".toast");
    if (box) {
      box.remove(); // the toast first: one Escape closes one thing
    } else if (sheet().childElementCount > 0) {
      closeSheet();
    }
  });

  // The start form: the timer field only for a tournament. Also after an htmx swap (the form
  // comes back with its errors) and on pageshow (a form restored from the back/forward cache).
  function syncKind() {
    for (const form of document.querySelectorAll("[data-kind-form]")) {
      const cash = form.querySelector('input[name="kind"][value="cash"]:checked') !== null;
      for (const field of form.querySelectorAll("[data-tour-only]")) {
        field.hidden = cash;
      }
    }
  }

  document.addEventListener("change", (event) => {
    if (event.target.closest("[data-kind-form]")) {
      syncKind();
    }
  });
  document.addEventListener("htmx:afterSwap", syncKind);
  window.addEventListener("pageshow", syncKind);
  syncKind();

  // The timer strip: remaining seconds as rendered, counted down from when it appeared.
  function tickTimer() {
    const strip = document.querySelector("[data-timer]");
    if (!strip || strip.hasAttribute("data-stopped")) {
      return;
    }
    strip.shownAt ??= performance.now();
    const remaining = Number(strip.dataset.remaining) * 1000 - (performance.now() - strip.shownAt);
    strip.querySelector("[data-clock]").textContent = window.BlindClock.format(remaining);
    const progress = strip.querySelector("[data-progress]");
    progress.value = Math.min(progress.max, progress.max - Math.max(remaining, 0) / 1000);
    if (remaining <= 0 && !strip.ended) {
      strip.ended = true;
      const board = document.getElementById("board");
      if (board) {
        htmx.trigger(board, "timer-end");
      }
    }
  }

  if (window.BlindClock) {
    setInterval(tickTimer, 500);
  }

  // The same toast as the server's (see live/_toast.html); CSS fades it out.
  function toast(text, warning = false) {
    const box = document.createElement("div");
    box.className = warning ? "toast toast-warn" : "toast";
    box.setAttribute("role", "status");
    const span = document.createElement("span");
    span.className = "toast-text";
    span.textContent = text;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "toast-close";
    close.dataset.toastClose = "";
    close.setAttribute("aria-label", "Закрыть");
    close.textContent = "×";
    box.append(span, close);
    document.getElementById("toast").replaceChildren(box);
  }

  // Dismissing a toast removes it (the #toast container stays for the next hx-swap-oob).
  const SLOP = 10; // px: a smaller move is still a tap
  const SWIPE = 96; // px, or 35% of the toast's width when that is less
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let drag = null; // the gesture that started on a toast: pointer, start, how it moved
  let swallowClick = false; // true only between a drag's pointerup and the end of that task

  function dismissToast(box, direction) {
    if (!direction || reducedMotion.matches) {
      box.remove();
      return;
    }
    box.classList.add("toast-leaving");
    box.addEventListener("transitionend", () => box.remove(), { once: true });
    setTimeout(() => box.remove(), 400); // no transitionend when nothing moved
    box.style.transform = `translateX(${direction * window.innerWidth}px)`;
  }

  document.addEventListener("pointerdown", (event) => {
    swallowClick = false;
    drag = null;
    const box = event.target.closest(".toast");
    if (box && event.isPrimary && event.button === 0) {
      drag = {
        box,
        id: event.pointerId,
        x: event.clientX,
        y: event.clientY,
        dx: 0,
        moved: false,
        horizontal: false,
      };
    }
  });

  document.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.id) {
      return;
    }
    const dx = event.clientX - drag.x;
    const dy = event.clientY - drag.y;
    if (!drag.moved) {
      if (Math.hypot(dx, dy) < SLOP) {
        return;
      }
      drag.moved = true;
      drag.horizontal = Math.abs(dx) > Math.abs(dy);
      if (drag.horizontal) {
        drag.box.setPointerCapture(event.pointerId);
        drag.box.classList.add("toast-dragging");
      }
    }
    if (drag.horizontal) {
      drag.dx = dx;
      drag.box.style.transform = `translateX(${dx}px)`;
    }
  });

  function endDrag(event) {
    if (event.type === "pointercancel") {
      swallowClick = false; // the browser took the gesture (a scroll): no click follows
    }
    if (!drag || event.pointerId !== drag.id) {
      return;
    }
    const { box, moved, horizontal, dx } = drag;
    drag = null;
    if (!moved) {
      return; // a tap: its click goes through ("отменить", "×")
    }
    box.classList.remove("toast-dragging");
    if (event.type === "pointercancel") {
      box.style.transform = "";
      return;
    }
    // Only the click this pointerup may produce, dispatched in the same task.
    swallowClick = true;
    setTimeout(() => {
      swallowClick = false;
    }, 0);
    if (horizontal && Math.abs(dx) >= Math.min(SWIPE, box.offsetWidth * 0.35)) {
      dismissToast(box, Math.sign(dx));
    } else {
      box.style.transform = "";
    }
  }

  document.addEventListener("pointerup", endDrag);
  document.addEventListener("pointercancel", endDrag);

  window.addEventListener(
    "click",
    (event) => {
      if (swallowClick) {
        swallowClick = false;
        event.preventDefault();
        event.stopPropagation();
        return;
      }
      const close = event.target.closest("[data-toast-close]");
      if (close) {
        close.closest(".toast")?.remove();
      }
    },
    true,
  );

  document.addEventListener("animationend", (event) => {
    if (event.animationName === "toast-life" && event.target.matches(".toast")) {
      event.target.remove();
    }
  });

  async function share(button) {
    const url = button.dataset.share;
    const data = { title: button.dataset.shareTitle, url };
    if (navigator.share && (!navigator.canShare || navigator.canShare(data))) {
      try {
        await navigator.share(data);
        return;
      } catch (error) {
        if (error.name === "AbortError") {
          return; // the organizer closed the share sheet
        }
      }
    }
    try {
      await navigator.clipboard.writeText(url);
      toast("Ссылка на табло скопирована.");
    } catch {
      const input = document.getElementById("display-link");
      input?.select(); // no clipboard either: leave it selected for a manual copy
      toast("Скопируйте ссылку из поля «Табло».", true);
    }
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-share]");
    if (button) {
      share(button);
    }
  });
})();
