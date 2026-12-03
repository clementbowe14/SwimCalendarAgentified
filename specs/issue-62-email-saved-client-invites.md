# Issue 62 — Email a saved client’s invitation

- Show an Email invite action for active links associated with a saved client. New-client links can be copied and shared.
- Queue the invitation through the authenticated delivery endpoint. Reuse one idempotency key for the same link across repeated taps and retries.
- Before intake exists, use the active, provider-owned client’s email. Validate the same source and address before dispatch. Keep intake-backed events compatible with their original contact source.
- Surface missing or invalid email through the existing recovery workflow. Correct a saved-client invite on the profile without creating or overwriting intake.
- Verify the first invite, replay, recipient changes, deactivation, and coach browser action using synthetic contacts.
