import type { NotificationStatus } from "../api/types";

const labels: Record<NotificationStatus["status"], string> = {
  queued: "queued", processing: "processing", accepted: "accepted by provider (delivery unconfirmed)",
  delivered: "delivered", failed: "failed", skipped: "skipped",
};

export function NotificationDelivery({
  notifications,
  showHistoryLabel = false,
}: {
  notifications: NotificationStatus[];
  showHistoryLabel?: boolean;
}) {
  const confirmationEmail = notifications.find((item) => item.kind === "confirmation" && item.channel === "email");
  return <div className="delivery-row" aria-live="polite">
    {showHistoryLabel && confirmationEmail && (
      <p className="eyebrow">Confirmation message history</p>
    )}
    {confirmationEmail && <span className="delivery-chip">Email: {labels[confirmationEmail.status]}</span>}
  </div>;
}
