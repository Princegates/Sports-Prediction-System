import { useEffect, useState } from "react";
import { fetchBranding } from "../api";

// One request per page load, shared by every button on the page.
let channelUrl: Promise<string | null> | null = null;

function loadChannelUrl(): Promise<string | null> {
  if (!channelUrl) {
    channelUrl = fetchBranding()
      .then((b) => b.telegram_channel_url || null)
      .catch(() => {
        channelUrl = null; // try again on the next page
        return null;
      });
  }
  return channelUrl;
}

function TelegramIcon() {
  return (
    <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden focusable="false">
      <path
        fill="currentColor"
        d="M21.94 4.66 18.9 19.04c-.23 1.01-.83 1.26-1.68.79l-4.64-3.42-2.24 2.16c-.25.25-.46.46-.94.46l.33-4.75 8.64-7.8c.38-.33-.08-.52-.58-.19L7.11 13.02l-4.6-1.44c-1-.31-1.02-1-.21-1.48L20.33 3.2c.83-.31 1.56.19 1.61 1.46Z"
      />
    </svg>
  );
}

/** "Join our free Telegram channel" -- the channel the bot posts the free picks and their results in (Admin ->
 * Settings -> Telegram channel). Shows nothing until a public channel is saved there. ``variant``: a full button
 * with an optional ``note`` beside it (home page, Dashboard) or a plain link (the footer). */
export function TelegramChannelLink({ variant = "button", note }: { variant?: "button" | "link"; note?: string }) {
  const [url, setUrl] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    loadChannelUrl().then((u) => live && setUrl(u));
    return () => {
      live = false;
    };
  }, []);

  if (!url) return null;
  if (variant === "link") {
    return (
      <a href={url} target="_blank" rel="noreferrer noopener">
        Telegram channel
      </a>
    );
  }
  return (
    <div className="telegram-cta">
      <a className="btn telegram-btn" href={url} target="_blank" rel="noreferrer noopener">
        <TelegramIcon />
        <span>Join our free Telegram channel</span>
      </a>
      {note && <span className="meta">{note}</span>}
    </div>
  );
}
