/*
 * Theme admin: a "прослушать" player follows its sound select, so the organizer hears a sound
 * before saving. Selects are marked data-sound-select (live.admin.SoundSelect): empty on an event
 * row, whose player is in the same row; otherwise the name of its player elsewhere on the page
 * (audio[data-sound-player="<name>"], the theme's level sound). Each option carries its URL; a
 * sound just added through the "+" popup has none until the theme is saved, so the player hides.
 * Delegated, so rows added with "Добавить" work too.
 */
(() => {
  "use strict";

  const playerOf = (select) => {
    const name = select.dataset.soundSelect;
    if (name) {
      return document.querySelector(`audio[data-sound-player="${CSS.escape(name)}"]`);
    }
    return select.closest("tr, .form-group")?.querySelector("audio[data-sound-player]");
  };

  document.addEventListener("change", (event) => {
    const select = event.target;
    if (!(select instanceof HTMLSelectElement) || !select.hasAttribute("data-sound-select")) {
      return;
    }
    const player = playerOf(select);
    if (!player) {
      return;
    }
    const url = select.selectedOptions[0]?.dataset.soundUrl || "";
    player.pause();
    if (url) {
      player.src = url;
    } else {
      player.removeAttribute("src");
    }
    player.load();
    player.hidden = !url;
  });
})();
