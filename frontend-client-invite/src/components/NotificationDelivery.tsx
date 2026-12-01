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
  const confirmationNotifications = notifications.filter((item) => item.kind === "confirmation");
  return <div className="delivery-row" aria-live="polite">
    {showHistoryLabel && confirmationNotifications.length > 0 && (
      <p className="eyebrow">Confirmation message history</p>
    )}
    {confirmationNotifications.map((item) => (
      <span className="delivery-chip" key={item.channel}>{item.channel === "sms" ? "Text" : "Email"}: {labels[item.status]}</span>
    ))}
  </div>;
}
