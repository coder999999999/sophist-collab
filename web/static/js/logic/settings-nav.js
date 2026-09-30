// Settings dialog navigation: which section shows, and arrow-key moves in
// the section list. Pure, so web/tests/settings-nav.test.js can cover it.

export const SECTIONS = [
  { id: "conversation", label: "Conversation" },
  { id: "audio", label: "Audio" },
  { id: "models", label: "Models" },
  { id: "lookups", label: "Lookups" },
  { id: "keys", label: "Keys" },
  { id: "privacy", label: "Privacy" },
  { id: "display", label: "Display" },
  { id: "advanced", label: "Advanced" },
];

export const SECTION_KEY = "sophist:settings-section";

// A remembered or requested id, or the first section when it's unknown.
export function normalizeSection(id) {
  return SECTIONS.some((s) => s.id === id) ? id : SECTIONS[0].id;
}

// The section a key moves to from `current`, or null when the key isn't a
// list key. Up/Down for the vertical list, Left/Right for the phone strip.
export function sectionForKey(current, key) {
  const i = SECTIONS.findIndex((s) => s.id === current);
  const last = SECTIONS.length - 1;
  switch (key) {
    case "ArrowDown":
    case "ArrowRight":
      return SECTIONS[i >= last ? 0 : i + 1].id;
    case "ArrowUp":
    case "ArrowLeft":
      return SECTIONS[i <= 0 ? last : i - 1].id;
    case "Home":
      return SECTIONS[0].id;
    case "End":
      return SECTIONS[last].id;
    default:
      return null;
  }
}
