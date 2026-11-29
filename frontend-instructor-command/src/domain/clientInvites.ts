import type { ClientInvite } from "../api/types.js";

export function clientInviteStatus(invite: ClientInvite, now = Date.now()): ClientInvite["status"] {
  return invite.status === "active" && Date.parse(invite.expires_at) <= now ? "expired" : invite.status;
}

export function clientInviteShareUrl(invite: ClientInvite, now = Date.now()): string | null {
  const value = invite.share_url;
  if (!value || clientInviteStatus(invite, now) !== "active" || /[\s\\]/.test(value)) return null;

  try {
    const url = new URL(value);
    const isLoopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    const allowedOrigin = url.protocol === "https:" || (url.protocol === "http:" && isLoopback);
    if (
      allowedOrigin && !url.username && !url.password && !url.hash && url.pathname === "/"
      && url.searchParams.size === 1 && url.searchParams.get("invite_token") === invite.id
    ) return value;
  } catch {
    return null;
  }

  return null;
}
