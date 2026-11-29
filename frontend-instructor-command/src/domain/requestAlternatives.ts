import type { Id, LessonRequest, RequestStatus } from "../api/types.js";

export const MAX_REQUEST_ALTERNATIVES = 5;

export function canOfferRequestAlternatives(status: RequestStatus): boolean {
  return status === "pending" || status === "needs_alternatives";
}

export function isValidAlternativeSelection(slotIds: readonly Id[]): boolean {
  return slotIds.length >= 1
    && slotIds.length <= MAX_REQUEST_ALTERNATIVES
    && new Set(slotIds).size === slotIds.length;
}

export function sameRequestForAlternativeSearch(before: LessonRequest, after: LessonRequest | undefined): boolean {
  return !!after
    && before.id === after.id
    && before.status === after.status
    && before.requested_slot.id === after.requested_slot.id
    && before.requested_slot.start_time === after.requested_slot.start_time
    && before.requested_slot.end_time === after.requested_slot.end_time;
}
