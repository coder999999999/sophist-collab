// Discord chip in the top bar. With the Discord integration on, speaker
// names come straight from Discord instead of voice matching, which is far
// more reliable on Discord calls. The chip shows whether that link is up and
// offers a one-tap Connect when it isn't (Discord closed, or the Authorize
// dialog was dismissed). Hidden entirely when discord.enabled is false.

import { toast } from "./dom.js";

export function initDiscord(ctx) {
  const { transport } = ctx;
  const chip = document.getElementById("discord-chip");
  const text = document.getElementById("discord-text");
  let state = null;
  let wasConnected = false;

  function render() {
    const s = state;
    if (!s || !s.enabled) {
      chip.hidden = true;
      return;
    }
    // Connected: the presence avatars say it; the chip only asks for attention.
    chip.hidden = !!s.connected;
    chip.classList.toggle("ok", !!s.connected);
    chip.classList.toggle("bad", !s.connected && !s.connecting);
    if (s.connected) {
      const n = (s.members || []).length;
      text.textContent = s.channel_name ? String(n || "") : "–";
      chip.title = s.channel_name ? `Discord · ${s.channel_name}${n ? ` · ${n} people` : ""}` : "Discord · not in voice";
      chip.disabled = true;
    } else if (s.connecting) {
      text.textContent = "…";
      chip.title = "Discord may be showing an Authorize 'Streamkit' dialog.";
      chip.disabled = true;
    } else {
      text.textContent = "Connect";
      chip.title = s.last_error || "Connect for real speaker names on Discord calls.";
      chip.disabled = false;
    }
    chip.setAttribute("aria-label", chip.title);
    if (s.connected && !wasConnected) toast("Discord connected: speaker names now come from Discord.");
    wasConnected = !!s.connected;
  }

  async function refresh() {
    state = await transport.get("/api/discord/state");
    render();
    ctx.store.emit("presence");
  }

  chip.addEventListener("click", async () => {
    try {
      state = await transport.send("POST", "/api/discord/connect", {});
      render();
      toast("Check Discord: approve 'Streamkit' if it asks.", { timeout: 8000 });
    } catch (err) {
      toast(err.detail || err.message, { kind: "error", timeout: 10000 });
    }
  });

  refresh();
  return {
    handle(topic, data) {
      if (topic === "discord.state") {
        state = data;
        render();
        ctx.store.emit("presence");
      }
    },
    refresh,
    state: () => state,
  };
}
