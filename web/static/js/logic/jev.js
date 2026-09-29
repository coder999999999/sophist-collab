// Jev gate feature switch (WP11): what the settings checkbox shows and
// what an Apply sends. Pure, so web/tests/jev.test.js can cover it.

// { shown, checked, disabled, note } for the checkbox. `consent` is the
// consent checkbox as currently ticked in the form (may be unsaved).
export function jevSwitch(settings, consent) {
  const j = settings?.jev;
  if (!j) return { shown: false, checked: false, disabled: true, note: "" };
  if (!j.available) {
    return { shown: true, checked: !!j.enabled, disabled: !j.enabled, note: j.reason || "TypeSafe Jev is not available." };
  }
  if (!consent) {
    return { shown: true, checked: false, disabled: true, note: "Needs “Send transcript text to cloud models”." };
  }
  return { shown: true, checked: !!j.enabled, disabled: false, note: "" };
}

// The `jev` part of a PUT /api/brain/settings body, or null when unchanged.
export function jevPatch(settings, checked, consent) {
  const j = settings?.jev;
  if (!j) return null;
  const want = !!checked && !!consent;
  return want === !!j.enabled ? null : { enabled: want };
}

// The gate as a cloud "lane" for the disclosure lines, or null.
export function jevCloudLane(settings) {
  const j = settings?.jev;
  return j?.enabled ? { lane: "gate", provider: "typesafe", label: j.label || "TypeSafe Jev" } : null;
}
